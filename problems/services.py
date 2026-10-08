"""
Migration service: the whole Polygon -> PostgreSQL -> cloud storage flow.

    fetch_problem()                Polygon  -> "bundle" dict (cached in Redis)
    migrate_problem_to_db()        bundle   -> Problem, tags, SampleTestCase rows
    migrate_test_cases_to_db()     bundle   -> ProblemTestCase rows
    upload_test_cases_to_storage() bundle   -> test_cases/{id}/{n}, {n}.a files
    verify_storage()               storage  -> listing + completeness check

Views only call these functions; nothing here knows which storage provider is
in use (that is hidden behind problems.storage.TestCaseStorage).
"""
import html
import logging
import re
from dataclasses import dataclass, field

import lxml.html
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.text import slugify

from . import cache
from .models import Problem, ProblemTag, ProblemTestCase, SampleTestCase
from .polygon_api import PolygonAPI, PolygonAPIError, PolygonAuthError, PolygonConfigError, PolygonNotFoundError
from .storage import StorageError, TestCaseStorage, input_path, output_path, problem_prefix

logger = logging.getLogger(__name__)

# ProblemTestCase rows store a preview of each test (the full files live in
# cloud storage). This keeps the starter-code design of 260 characters.
DB_TEST_PREVIEW_CHARS = 260
MIN_TAGS = 2
MAX_TAG_LENGTH = 100
POLYGON_ID_RE = re.compile(r"^\d{1,10}$")
STANDARD_CHECKERS = {"ncmp", "fcmp", "hcmp", "lcmp", "nyesno", "rcmp4", "rcmp6", "rcmp9", "wcmp", "yesno"}
VALID_DIFFICULTIES = {key for key, _ in Problem.DIFFICULTY_CHOICES}


class ValidationError(Exception):
    """Bad user input. Message is shown to the user (HTTP 400)."""


class MigrationError(Exception):
    """A step failed. Message is shown to the user."""


# --------------------------------------------------------------- validation

def validate_polygon_id(raw) -> str:
    value = (raw or "").strip()
    if not value:
        raise ValidationError("Please enter a Polygon problem ID.")
    if not POLYGON_ID_RE.match(value):
        raise ValidationError(
            f'"{value[:20]}" is not a valid Polygon problem ID. It is the number shown in the '
            "problem list on polygon.codeforces.com (e.g. 412345)."
        )
    return value


def validate_difficulty(raw) -> str:
    value = (raw or "").strip().lower()
    if value not in VALID_DIFFICULTIES:
        raise ValidationError("Please select a difficulty (Easy, Medium or Hard).")
    return value


def validate_tags(raw_tags) -> list[str]:
    tags, seen = [], set()
    for raw in raw_tags or []:
        tag = re.sub(r"\s+", " ", (raw or "").strip())
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise ValidationError(f'Tag "{tag[:30]}..." is longer than {MAX_TAG_LENGTH} characters.')
        if tag.lower() not in seen:
            seen.add(tag.lower())
            tags.append(tag)
    if len(tags) < MIN_TAGS:
        raise ValidationError(f"Please add at least {MIN_TAGS} tags (you added {len(tags)}).")
    return tags


# --------------------------------------------------------- HTML statements

_DANGEROUS_TAGS = {"script", "style", "iframe", "object", "embed", "form", "input", "button", "link", "meta", "base"}


def sanitize_html(fragment: str) -> str:
    """Remove scripts, event handlers and javascript: URLs from statement HTML."""
    if not fragment or not fragment.strip():
        return ""
    root = lxml.html.fragment_fromstring(fragment, create_parent="div")
    for el in list(root.iter()):
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in _DANGEROUS_TAGS:
            el.drop_tree()
            continue
        for attr in list(el.attrib):
            value = el.attrib[attr].strip().lower()
            if attr.lower().startswith("on") or (attr.lower() in ("href", "src") and value.startswith(("javascript:", "data:text"))):
                del el.attrib[attr]
    inner = (root.text or "") + "".join(lxml.html.tostring(c, encoding="unicode") for c in root)
    return inner.strip()


def text_to_html(text: str) -> str:
    """Polygon statements API returns plain text/LaTeX; turn paragraphs into <p>."""
    if not text or not text.strip():
        return ""
    paragraphs = re.split(r"\n\s*\n", text.strip())
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)


def parse_problem_html(html_content: str) -> dict:
    """Extract title, legend, input/output spec and notes from Polygon's problem.html."""
    tree = lxml.html.fromstring(html_content)

    def section(class_name):
        divs = tree.xpath(f'//div[contains(concat(" ", normalize-space(@class), " "), " {class_name} ")]')
        if not divs:
            return ""
        parts = []
        for child in divs[0]:
            if child.tag == "div" and "section-title" in (child.get("class") or ""):
                continue
            parts.append(lxml.html.tostring(child, encoding="unicode", with_tail=True))
        content = ((divs[0].text or "") + "".join(parts)).strip()
        return re.sub(r"^(<p>\s*</p>)+", "", content)

    title_divs = tree.xpath('//div[contains(concat(" ", normalize-space(@class), " "), " title ")]')
    return {
        "title": title_divs[0].text_content().strip() if title_divs else "",
        "legend": section("legend"),
        "input_format": section("input-specification"),
        "output_format": section("output-specification"),
        "notes": section("note"),
    }


def normalize_checker(raw: str) -> str:
    name = (raw or "").strip()
    if name.startswith("std::"):
        name = name[5:]
    if name.endswith(".cpp"):
        name = name[:-4]
    return name if name in STANDARD_CHECKERS else ("custom" if name else "ncmp")


# ------------------------------------------------------------------- fetch

@dataclass
class FetchResult:
    bundle: dict
    from_cache: bool


def fetch_problem(polygon_id: str, *, force_refresh=False, api: PolygonAPI | None = None) -> FetchResult:
    """
    Fetch everything needed for review and migration. Uses the Redis cache
    unless ``force_refresh``. Raises PolygonAPIError subclasses on failure.
    """
    polygon_id = validate_polygon_id(polygon_id)
    if not force_refresh:
        cached = cache.load_problem(polygon_id)
        if cached and cached.get("polygon_id") == polygon_id:
            return FetchResult(cached, True)

    api = api or PolygonAPI()
    warnings = []

    info = api.get_problem_info(polygon_id)  # fails fast on bad credentials / unknown problem
    if info.get("interactive"):
        warnings.append("This is an interactive problem; the judge needs an interactor that is not migrated.")
    api.update_working_copy(polygon_id)

    statements = api.get_statements(polygon_id)
    lang = "english" if "english" in statements else next(iter(statements), None)
    st = statements.get(lang, {}) if lang else {}

    statement_source = "package"
    try:
        parsed = parse_problem_html(api.download_and_extract_package(polygon_id))
    except (PolygonAuthError, PolygonNotFoundError):
        raise
    except PolygonAPIError as exc:
        logger.info("Package unavailable for %s (%s); using statements API", polygon_id, exc)
        statement_source = "statements"
        parsed = {
            "title": st.get("name", ""),
            "legend": text_to_html(st.get("legend", "")),
            "input_format": text_to_html(st.get("input", "")),
            "output_format": text_to_html(st.get("output", "")),
            "notes": text_to_html(st.get("notes", "")),
        }
        warnings.append(
            "No built package was found on Polygon, so the statement was taken from the statements API "
            "(raw LaTeX). Build a package on Polygon for nicer formatting."
        )

    title = (st.get("name") or parsed["title"] or f"Polygon Problem {polygon_id}").strip()
    if not parsed["legend"]:
        warnings.append("The problem statement (legend) is empty on Polygon.")
    if not parsed["input_format"] or not parsed["output_format"]:
        warnings.append("The input or output format section is empty on Polygon.")

    checker_raw = api.get_checker(polygon_id)
    checker_type = normalize_checker(checker_raw)

    solution = None
    try:
        solution = api.get_main_solution(polygon_id)
    except PolygonAuthError:
        raise
    except PolygonAPIError as exc:
        warnings.append(f"Could not fetch the reference solution: {exc}")
    if solution is None:
        warnings.append("No reference (main) solution was found on Polygon.")

    tests = api.get_all_test_cases(polygon_id)
    if not tests:
        warnings.append("Polygon returned no tests for this problem. Add tests on Polygon, then fetch again.")
    sample_count = sum(1 for t in tests if t["is_sample"])

    bundle = {
        "polygon_id": polygon_id,
        "title": title,
        "slug": slugify(title) or f"problem-{polygon_id}",
        "statement_source": statement_source,
        "problem_statement": sanitize_html(parsed["legend"]),
        "input_format": sanitize_html(parsed["input_format"]),
        "output_format": sanitize_html(parsed["output_format"]),
        "notes": sanitize_html(parsed["notes"]),
        "time_limit": info.get("timeLimit", 1000),
        "memory_limit": info.get("memoryLimit", 256),
        "checker_raw": checker_raw,
        "checker_type": checker_type,
        "custom_checker": checker_raw if checker_type == "custom" else None,
        "solution": solution,
        "tests": tests,
        "sample_count": sample_count,
        "regular_count": len(tests) - sample_count,
        "warnings": warnings,
        "fetched_at": timezone.now().isoformat(),
    }
    bundle["cached"] = cache.store_problem(polygon_id, bundle)
    return FetchResult(bundle, False)


# --------------------------------------------------------------- database

def _unique_slug(base: str, polygon_id: str, exclude_pk=None) -> str:
    base = (base or f"problem-{polygon_id}")[:240]
    qs = Problem.objects.all()
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    if not qs.filter(slug=base).exists():
        return base
    candidate = f"{base}-{polygon_id}"
    n = 2
    while qs.filter(slug=candidate).exists():
        candidate = f"{base}-{polygon_id}-{n}"
        n += 1
    return candidate


def migrate_problem_to_db(bundle: dict, difficulty, tags) -> tuple[Problem, bool]:
    """Create or update the Problem row (+ tags and sample tests). Returns (problem, created)."""
    difficulty = validate_difficulty(difficulty)
    tags = validate_tags(tags)
    polygon_id = bundle["polygon_id"]
    solution = bundle.get("solution") or {}

    fields = dict(
        title=bundle["title"][:255],
        difficulty=difficulty,
        problem_statement=bundle["problem_statement"],
        input_format=bundle["input_format"],
        output_format=bundle["output_format"],
        notes=bundle["notes"],
        time_limit=bundle["time_limit"],
        memory_limit=bundle["memory_limit"],
        checker_type=bundle["checker_type"],
        test_case_count=len(bundle["tests"]),
        reference_solution=solution.get("source"),
        reference_solution_name=solution.get("name", "")[:255],
        reference_solution_language=solution.get("language", "")[:64],
    )
    try:
        with transaction.atomic():
            problem = Problem.objects.select_for_update().filter(polygon_id=polygon_id).first()
            created = problem is None
            if created:
                problem = Problem(polygon_id=polygon_id)
            for k, v in fields.items():
                setattr(problem, k, v)
            problem.slug = _unique_slug(bundle["slug"], polygon_id, exclude_pk=problem.pk)
            problem.save()

            tag_objs = [ProblemTag.objects.get_or_create(tag_name=t)[0] for t in tags]
            problem.extra_tags.set(tag_objs)

            # Replace sample tests (removes stale ones if samples changed on Polygon).
            SampleTestCase.objects.filter(problem=problem).delete()
            SampleTestCase.objects.bulk_create([
                SampleTestCase(problem=problem, input=t["input"].rstrip(), output=t["output"].rstrip(), order=n)
                for n, t in enumerate((t for t in bundle["tests"] if t["is_sample"]), start=1)
            ])
    except DatabaseError as exc:
        logger.exception("DB error migrating problem %s", polygon_id)
        raise MigrationError(f"Database error while saving the problem ({type(exc).__name__}). Nothing was saved.") from exc
    return problem, created


def migrate_test_cases_to_db(problem: Problem, bundle: dict) -> int:
    """Replace the problem's ProblemTestCase rows with the fetched tests. Returns the count."""
    tests = bundle["tests"]
    if not tests:
        raise MigrationError("There are no test cases to migrate. Add tests on Polygon and fetch again.")
    try:
        with transaction.atomic():
            ProblemTestCase.objects.filter(problem=problem).delete()
            ProblemTestCase.objects.bulk_create([
                ProblemTestCase(
                    problem=problem,
                    order=t["index"],
                    is_sample=t["is_sample"],
                    input=t["input"].rstrip()[:DB_TEST_PREVIEW_CHARS],
                    output=t["output"].rstrip()[:DB_TEST_PREVIEW_CHARS],
                    description=t.get("description", ""),
                )
                for t in tests
            ])
            problem.test_case_count = len(tests)
            problem.test_cases_migrated_at = timezone.now()
            problem.save(update_fields=["test_case_count", "test_cases_migrated_at"])
    except DatabaseError as exc:
        logger.exception("DB error migrating tests for problem %s", problem.pk)
        raise MigrationError(f"Database error while saving test cases ({type(exc).__name__}). Nothing was saved.") from exc
    return len(tests)


# ---------------------------------------------------------------- storage

@dataclass
class UploadReport:
    target: str
    storage_problem_id: int
    expected: int = 0
    uploaded_tests: list = field(default_factory=list)
    failed_tests: list = field(default_factory=list)   # [(test_number, message)]
    stale_deleted: list = field(default_factory=list)
    checker_file: str | None = None
    checker_warning: str | None = None
    verification: dict | None = None

    @property
    def ok(self):
        return not self.failed_tests and bool(self.verification and self.verification["complete"])


def upload_test_cases_to_storage(problem: Problem, bundle: dict, storage: TestCaseStorage, api: PolygonAPI | None = None) -> UploadReport:
    """
    Upload every test as test_cases/{problem.id}/{n} and {n}.a, where n is the
    Polygon test index. Existing files are overwritten (never deleted first),
    so a failure part-way never leaves storage emptier than before. Files that
    no longer belong to the problem are removed only after a fully successful
    upload. Finishes by re-listing storage to verify every file is present.
    """
    tests = bundle["tests"]
    if not tests:
        raise MigrationError("There are no test cases to upload.")
    storage.check_connection()  # raises StorageError with a clear message

    report = UploadReport(target=storage.describe(), storage_problem_id=problem.pk, expected=len(tests))
    for t in tests:
        n = t["index"]
        try:
            storage.upload_test_case(problem.pk, n, t["input"], t["output"])
            report.uploaded_tests.append(n)
        except StorageError as exc:
            report.failed_tests.append((n, str(exc)))

    if bundle.get("custom_checker"):
        try:
            checker_api = api or PolygonAPI()
            artifact = checker_api.build_custom_checker_artifact(bundle["polygon_id"], bundle["custom_checker"])
            if artifact:
                name, data = artifact
                path = f"{problem_prefix(problem.pk)}{name}"
                storage.upload(path, data)
                report.checker_file = path
                if checker_api.last_checker_note:
                    report.checker_warning = f"Custom checker: {checker_api.last_checker_note} ({path})."
            else:
                report.checker_warning = "Custom checker source could not be fetched from Polygon."
        except (StorageError, PolygonAPIError) as exc:
            report.checker_warning = f"Custom checker was not uploaded: {exc}"

    if not report.failed_tests:
        keep = {input_path(problem.pk, t["index"]) for t in tests} | {output_path(problem.pk, t["index"]) for t in tests}
        if report.checker_file:
            keep.add(report.checker_file)
        for f in storage.list(problem_prefix(problem.pk)):
            if f.path not in keep:
                storage.delete(f.path)
                report.stale_deleted.append(f.path)

    report.verification = verify_storage(problem, storage, bundle)
    if report.ok:
        problem.storage_uploaded_at = timezone.now()
        problem.storage_provider = storage.name
        problem.storage_file_count = 2 * len(tests)
        problem.save(update_fields=["storage_uploaded_at", "storage_provider", "storage_file_count"])
    return report


def verify_storage(problem: Problem, storage: TestCaseStorage, bundle: dict | None = None) -> dict:
    """
    List test_cases/{problem.id}/ and check that an input and an output file
    exists for every expected test (and, when the bundle is known, that the
    sizes match what Polygon returned).
    """
    files = storage.list_problem_files(problem.pk)
    by_path = {f.path: f.size for f in files}
    if bundle:
        expected = {t["index"]: t for t in bundle["tests"]}
    else:
        expected = {i: None for i in ProblemTestCase.objects.filter(problem=problem).values_list("order", flat=True)}
        if not expected:
            expected = {i: None for i in range(1, problem.test_case_count + 1)}

    missing, size_mismatch = [], []
    for n, t in sorted(expected.items()):
        for path, content in ((input_path(problem.pk, n), t and t["input"]), (output_path(problem.pk, n), t and t["output"])):
            if path not in by_path:
                missing.append(path)
            elif content is not None and by_path[path] != len(content.encode("utf-8")):
                size_mismatch.append(path)
    return {
        "prefix": problem_prefix(problem.pk),
        "files": [{"path": f.path, "size": f.size} for f in files],
        "expected_tests": len(expected),
        "missing": missing,
        "size_mismatch": size_mismatch,
        "complete": bool(expected) and not missing and not size_mismatch,
    }


def read_test_pair(problem: Problem, storage: TestCaseStorage, test_number: int, limit=5000) -> dict:
    """Download one input/output pair from storage for display."""
    out = {"test_number": test_number}
    for key, path in (("input", input_path(problem.pk, test_number)), ("output", output_path(problem.pk, test_number))):
        data = storage.read(path).decode("utf-8", errors="replace")
        out[key] = data[:limit]
        out[f"{key}_path"] = path
        out[f"{key}_truncated"] = len(data) > limit
    return out


__all__ = [
    "ValidationError", "MigrationError", "PolygonConfigError", "fetch_problem", "migrate_problem_to_db",
    "migrate_test_cases_to_db", "upload_test_cases_to_storage", "verify_storage", "read_test_pair",
]
