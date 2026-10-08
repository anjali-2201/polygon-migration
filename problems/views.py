"""
Staff-only migration UI.

One page (``index``) drives every step; each button POSTs an ``action``:

    fetch            Polygon -> review (always fresh, then cached in Redis)
    migrate_problem  save Problem + difficulty + tags + samples to PostgreSQL
    migrate_tests    save every test case to PostgreSQL (ProblemTestCase)
    upload_storage   upload test files to cloud storage, then verify
    verify_storage   list the problem's folder in storage and check completeness
    view_pair        download one input/output pair from storage

The heavy lifting lives in ``problems.services``; this module only validates
the request, calls the service, and turns exceptions into user-friendly
messages with sensible HTTP status codes.
"""
import json
import logging

from django.conf import settings
from django.contrib.auth.decorators import user_passes_test
from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.shortcuts import render

from . import cache, services
from .models import Problem, ProblemTag, ProblemTestCase
from .polygon_api import PolygonAPIError, PolygonAuthError, PolygonConfigError, PolygonNotFoundError
from .storage import StorageAuthError, StorageConfigError, StorageError, get_storage

logger = logging.getLogger(__name__)

staff_required = user_passes_test(lambda u: u.is_authenticated and u.is_staff, login_url="/users/login/")

ACTIONS = {"fetch", "migrate_problem", "migrate_tests", "upload_storage", "verify_storage", "view_pair"}
PREVIEW_CHARS = 120
MODAL_CHARS = 20000


def _error_status(exc):
    """Map an exception to (http_status, title)."""
    if isinstance(exc, services.ValidationError):
        return 400, "Invalid input"
    if isinstance(exc, PolygonConfigError):
        return 503, "Polygon is not configured"
    if isinstance(exc, PolygonAuthError):
        return 502, "Polygon authentication failed"
    if isinstance(exc, PolygonNotFoundError):
        return 404, "Problem not found on Polygon"
    if isinstance(exc, PolygonAPIError):
        return 502, "Polygon request failed"
    if isinstance(exc, StorageConfigError):
        return 503, "Storage is not configured"
    if isinstance(exc, StorageAuthError):
        return 502, "Storage authentication failed"
    if isinstance(exc, StorageError):
        return 502, "Storage operation failed"
    if isinstance(exc, services.MigrationError):
        return 500, "Migration failed"
    return 500, "Unexpected error"


def system_status():
    """Health of each dependency, without exposing any secret values."""
    status = {}
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        status["database"] = {"ok": True, "detail": f"PostgreSQL ({settings.DATABASES['default'].get('NAME')})"}
    except DatabaseError as exc:
        status["database"] = {"ok": False, "detail": f"Cannot reach PostgreSQL ({type(exc).__name__})"}
    status["redis"] = (
        {"ok": True, "detail": f"{settings.REDIS_HOST}:{settings.REDIS_PORT}"}
        if cache.redis_available()
        else {"ok": False, "detail": "Not reachable - app still works, but every step re-fetches from Polygon"}
    )
    polygon_ok = bool(settings.POLYGON_API_KEY and settings.POLYGON_API_SECRET)
    status["polygon"] = {"ok": polygon_ok, "detail": "API key and secret set" if polygon_ok else "POLYGON_API_KEY / POLYGON_API_SECRET missing in .env"}
    try:
        status["storage"] = {"ok": True, "detail": get_storage().describe()}
    except StorageError as exc:
        status["storage"] = {"ok": False, "detail": str(exc)}
    return status


def _test_rows(bundle):
    rows = []
    for t in bundle.get("tests", []):
        rows.append({
            "index": t["index"],
            "is_sample": t["is_sample"],
            "manual": t.get("manual", False),
            "description": t.get("description", ""),
            "input_preview": t["input"][:PREVIEW_CHARS],
            "output_preview": t["output"][:PREVIEW_CHARS],
            "input_more": len(t["input"]) > PREVIEW_CHARS,
            "output_more": len(t["output"]) > PREVIEW_CHARS,
            "input_size": len(t["input"].encode("utf-8")),
            "output_size": len(t["output"].encode("utf-8")),
        })
    return rows


@staff_required
def health(request):
    status = system_status()
    return JsonResponse({"ok": all(s["ok"] for s in status.values()), "components": status},
                        status=200 if status["database"]["ok"] else 503)


@staff_required
def index(request):
    ctx = {"alerts": [], "difficulty_choices": Problem.DIFFICULTY_CHOICES, "min_tags": services.MIN_TAGS}
    http_status = 200

    def alert(level, title, text, items=None):
        ctx["alerts"].append({"level": level, "title": title, "text": text, "items": items or []})

    if request.method == "POST":
        action = request.POST.get("action", "fetch")
        if action not in ACTIONS:
            action = "fetch"
        ctx["last_action"] = action
        raw_id = request.POST.get("problem_id", "")
        ctx["problem_id"] = raw_id.strip()[:20]
        bundle = None
        try:
            polygon_id = services.validate_polygon_id(raw_id)
            result = services.fetch_problem(polygon_id, force_refresh=(action == "fetch"))
            bundle = result.bundle
            ctx["from_cache"] = result.from_cache
            db_problem = Problem.objects.filter(polygon_id=polygon_id).first()
            ctx["db_problem"] = db_problem

            if action == "fetch":
                alert("success", "Fetched from Polygon",
                      f'"{bundle["title"]}": {len(bundle["tests"])} tests '
                      f'({bundle["sample_count"]} samples, {bundle["regular_count"]} regular). Review it below.')

            elif action == "migrate_problem":
                ctx["posted_difficulty"] = request.POST.get("difficulty", "")
                ctx["posted_tags"] = request.POST.getlist("tags")
                db_problem, created = services.migrate_problem_to_db(
                    bundle, request.POST.get("difficulty"), request.POST.getlist("tags"))
                alert("success", "Problem saved to PostgreSQL",
                      f'{"Created" if created else "Updated"} problem #{db_problem.pk} "{db_problem.title}" '
                      f'(difficulty: {db_problem.get_difficulty_display()}, '
                      f'tags: {", ".join(t.tag_name for t in db_problem.extra_tags.all())}, '
                      f"{db_problem.sample_test_cases.count()} sample tests).")

            elif action in ("migrate_tests", "upload_storage", "verify_storage", "view_pair"):
                if not db_problem:
                    raise services.ValidationError("Migrate the problem to the database first (step 3).")

                if action == "migrate_tests":
                    count = services.migrate_test_cases_to_db(db_problem, bundle)
                    alert("success", "Test cases saved to PostgreSQL",
                          f"Saved {count} rows in ProblemTestCase for problem #{db_problem.pk}. "
                          f"(The database keeps the first {services.DB_TEST_PREVIEW_CHARS} characters of each "
                          "input/output as a preview; full files go to cloud storage in the next step.)")

                elif action == "upload_storage":
                    report = services.upload_test_cases_to_storage(db_problem, bundle, get_storage())
                    ctx["upload_report"] = report
                    ctx["verification"] = report.verification
                    if report.ok:
                        alert("success", "Uploaded to cloud storage",
                              f"{len(report.uploaded_tests)} tests ({2 * len(report.uploaded_tests)} files) uploaded to "
                              f"{report.target} under {report.verification['prefix']} and verified.")
                    else:
                        http_status = 502
                        items = [f"Test {n}: {msg}" for n, msg in report.failed_tests]
                        items += [f"Missing after upload: {p}" for p in report.verification["missing"]]
                        items += [f"Size mismatch: {p}" for p in report.verification["size_mismatch"]]
                        alert("danger", "Upload incomplete",
                              f"{len(report.uploaded_tests)} of {report.expected} tests uploaded. "
                              "Fix the problem and click Upload again (existing files are overwritten).", items)
                    if report.checker_warning:
                        alert("warning", "Custom checker", report.checker_warning)

                elif action == "verify_storage":
                    ver = services.verify_storage(db_problem, get_storage(), bundle)
                    ctx["verification"] = ver
                    if ver["complete"]:
                        alert("success", "Storage verified",
                              f"All {ver['expected_tests']} input/output pairs are present under {ver['prefix']}.")
                    else:
                        alert("warning", "Storage incomplete",
                              f"{len(ver['missing'])} expected files are missing under {ver['prefix']}.",
                              ver["missing"][:20] + ver["size_mismatch"][:20])

                elif action == "view_pair":
                    storage = get_storage()
                    try:
                        n = int(request.POST.get("test_number", "1"))
                    except ValueError:
                        raise services.ValidationError("Test number must be an integer.")
                    ctx["verification"] = services.verify_storage(db_problem, storage, bundle)
                    ctx["pair"] = services.read_test_pair(db_problem, storage, n)

            ctx["db_problem"] = db_problem
        except Exception as exc:  # every failure becomes a readable message
            http_status, title = _error_status(exc)
            if http_status == 500 and not isinstance(exc, services.MigrationError):
                logger.exception("Unexpected error in action %s", action)
                alert("danger", title, "Something went wrong. Details were written to logs/project.log.")
            else:
                logger.warning("Action %s failed: %s", action, exc)
                alert("danger", title, str(exc))

        if bundle:
            ctx["bundle"] = bundle
            ctx["tests"] = _test_rows(bundle)
            ctx["modal_data"] = {
                str(t["index"]): {"input": t["input"][:MODAL_CHARS], "output": t["output"][:MODAL_CHARS]}
                for t in bundle["tests"]
            }
            for w in bundle.get("warnings", []):
                alert("warning", "Heads up", w)

    db_problem = ctx.get("db_problem")
    if db_problem:
        ctx["db_test_count"] = ProblemTestCase.objects.filter(problem=db_problem).count()
        ctx["selected_tags"] = ctx.get("posted_tags") or [t.tag_name for t in db_problem.extra_tags.all()]
        ctx["difficulty"] = ctx.get("posted_difficulty") or db_problem.difficulty
    else:
        ctx["selected_tags"] = ctx.get("posted_tags", [])
        ctx["difficulty"] = ctx.get("posted_difficulty", "")
    ctx["all_tags"] = list(ProblemTag.objects.order_by("tag_name").values_list("tag_name", flat=True))
    ctx["status"] = system_status()
    ctx["storage_provider"] = (settings.STORAGE_PROVIDER or "").lower()
    return render(request, "problems/index.html", ctx, status=http_status)
