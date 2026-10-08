"""
Tests for the Polygon -> PostgreSQL -> storage migration flow.

Polygon is replaced by ``FakePolygonSession`` (no network); storage uses the
local-folder provider or moto's in-memory S3. Run with:

    python manage.py test problems
"""
import hashlib
import json
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from . import cache, services
from .models import Problem, ProblemTag, ProblemTestCase, SampleTestCase
from .polygon_api import PolygonAPI, PolygonAPIError, PolygonAuthError, PolygonConfigError, PolygonNotFoundError
from .storage import StorageError, input_path, output_path
from .storage.local import LocalStorage

PROBLEM_HTML = """<html><body><div class="problem-statement">
<div class="header"><div class="title">Sum of Two</div></div>
<div class="legend"><p>Given <b>a</b> and <b>b</b>, print a+b.</p><script>alert(1)</script></div>
<div class="input-specification"><div class="section-title">Input</div><p>Two integers.</p></div>
<div class="output-specification"><div class="section-title">Output</div><p onclick="x()">One integer.</p></div>
<div class="note"><div class="section-title">Note</div><p>Easy.</p></div>
</div></body></html>"""


def make_tests(n_samples=3, n_regular=10):
    tests = []
    for i in range(1, n_samples + n_regular + 1):
        a, b = i, i * 10
        tests.append({"index": i, "manual": i <= n_samples, "useInStatements": i <= n_samples,
                      "description": f"case {i}", "input": f"{a} {b}\n", "output": f"{a + b}\n"})
    return tests


class FakeResponse:
    def __init__(self, body=b"", status=200, content_type="text/plain"):
        self.content = body if isinstance(body, bytes) else body.encode()
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self.encoding = "utf-8"

    @property
    def text(self):
        return self.content.decode("utf-8")

    def json(self):
        return json.loads(self.content)


class FakePolygonSession:
    """Mimics the Polygon API for one problem (id 1001)."""

    def __init__(self, tests=None, problem_id="1001", fail=None, with_package=True, with_solution=True):
        self.tests = tests if tests is not None else make_tests()
        self.problem_id = problem_id
        self.fail = fail  # None | "auth" | "notfound" | "timeout"
        self.with_package = with_package
        self.with_solution = with_solution
        self.calls = []

    @staticmethod
    def ok(result):
        return FakeResponse(json.dumps({"status": "OK", "result": result}), content_type="application/json")

    @staticmethod
    def failed(comment):
        return FakeResponse(json.dumps({"status": "FAILED", "comment": comment}), 400, "application/json")

    def post(self, url, data=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        self.calls.append(method)
        assert "apiSig" in data and "apiKey" in data and "time" in data
        if self.fail == "timeout":
            import requests
            raise requests.Timeout()
        if self.fail == "auth":
            return self.failed("apiKey: Incorrect API key")
        if str(data.get("problemId")) != self.problem_id:
            return self.failed("problemId: Problem not found")
        idx = int(data["testIndex"]) if "testIndex" in data else None
        test = next((t for t in self.tests if t["index"] == idx), None)
        if method == "problem.info":
            return self.ok({"inputFile": "stdin", "outputFile": "stdout", "interactive": False, "timeLimit": 2000, "memoryLimit": 256})
        if method == "problem.updateWorkingCopy":
            return self.ok(None)
        if method == "problem.statements":
            return self.ok({"english": {"name": "Sum of Two", "legend": "Given $a$ and $b$.", "input": "Two ints.", "output": "One int.", "notes": ""}})
        if method == "problem.packages":
            return self.ok([{"id": 7, "revision": 3, "state": "READY", "type": "linux"}] if self.with_package else [])
        if method == "problem.package":
            import io
            import zipfile
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("statements/.html/english/problem.html", PROBLEM_HTML)
            return FakeResponse(buf.getvalue(), content_type="application/zip")
        if method == "problem.checker":
            return self.ok("std::ncmp.cpp")
        if method == "problem.solutions":
            return self.ok([{"name": "wa.cpp", "tag": "WA", "sourceType": "cpp.g++17"},
                            {"name": "main.cpp", "tag": "MA", "sourceType": "cpp.g++17"}] if self.with_solution else [])
        if method == "problem.viewSolution":
            return FakeResponse("int main(){long long a,b;std::cin>>a>>b;std::cout<<a+b;}")
        if method == "problem.tests":
            return self.ok([{k: v for k, v in t.items() if k not in ("input", "output")} for t in self.tests])
        if method == "problem.testInput":
            return FakeResponse(test["input"]) if test else self.failed("testIndex: no such test")
        if method == "problem.testAnswer":
            return FakeResponse(test["output"]) if test else self.failed("testIndex: no such test")
        return self.failed(f"unknown method {method}")


def fake_api(**kw):
    return PolygonAPI(api_key="key", api_secret="secret", session=FakePolygonSession(**kw))


class NoRedisMixin:
    """Run without Redis so tests are deterministic and isolated."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(cache, "_redis", side_effect=ConnectionError("redis down"))
        p.start()
        self.addCleanup(p.stop)


# ------------------------------------------------------------------ Polygon

class PolygonAPITests(TestCase):
    def test_signature_follows_polygon_spec(self):
        api = PolygonAPI(api_key="xxx", api_secret="yyy", session=FakePolygonSession())
        with mock.patch("problems.polygon_api.time.time", return_value=1234567890), \
             mock.patch("problems.polygon_api.random.choices", return_value=list("123456")):
            params = {"problemId": 5, "testset": "tests"}
            sig = api._generate_api_sig("problem.info", params)
        expected = "123456" + hashlib.sha512(
            b"123456/problem.info?apiKey=xxx&problemId=5&testset=tests&time=1234567890#yyy").hexdigest()
        self.assertEqual(sig, expected)

    def test_missing_credentials(self):
        with self.assertRaises(PolygonConfigError):
            PolygonAPI(api_key="", api_secret="")

    def test_failed_responses_are_classified(self):
        with self.assertRaises(PolygonAuthError):
            fake_api(fail="auth").get_problem_info("1001")
        with self.assertRaises(PolygonNotFoundError):
            fake_api().get_problem_info("999")
        with self.assertRaises(PolygonAPIError):
            fake_api(fail="timeout").get_problem_info("1001")

    def test_secret_not_in_error_messages(self):
        try:
            fake_api(fail="auth").get_problem_info("1001")
        except PolygonAuthError as exc:
            self.assertNotIn("secret", str(exc))
        self.assertNotIn("secret", repr(fake_api()))

    def test_all_test_cases_mapping(self):
        tests = fake_api().get_all_test_cases("1001")
        self.assertEqual(len(tests), 13)
        self.assertEqual(tests[0], {"index": 1, "manual": True, "is_sample": True, "description": "case 1",
                                    "input": "1 10\n", "output": "11\n"})
        self.assertFalse(tests[5]["is_sample"])

    def test_main_solution_preferred_over_others(self):
        sol = fake_api().get_main_solution("1001")
        self.assertEqual(sol["name"], "main.cpp")
        self.assertIn("a+b", sol["source"])


class ParsingTests(TestCase):
    def test_parse_problem_html(self):
        parsed = services.parse_problem_html(PROBLEM_HTML)
        self.assertEqual(parsed["title"], "Sum of Two")
        self.assertIn("print a+b", parsed["legend"])
        self.assertNotIn("section-title", parsed["input_format"])
        self.assertIn("Two integers", parsed["input_format"])
        self.assertIn("Easy", parsed["notes"])

    def test_sanitize_html(self):
        clean = services.sanitize_html('<p onclick="x()">hi</p><script>alert(1)</script><a href="javascript:x">l</a>')
        self.assertNotIn("script", clean)
        self.assertNotIn("onclick", clean)
        self.assertNotIn("javascript", clean)
        self.assertIn("hi", clean)

    def test_checker_normalisation(self):
        self.assertEqual(services.normalize_checker("std::wcmp.cpp"), "wcmp")
        self.assertEqual(services.normalize_checker("my_checker.cpp"), "custom")
        self.assertEqual(services.normalize_checker(""), "ncmp")


class ValidationTests(TestCase):
    def test_polygon_id(self):
        self.assertEqual(services.validate_polygon_id(" 412345 "), "412345")
        for bad in ("", "abc", "12;DROP", "1" * 11):
            with self.assertRaises(services.ValidationError):
                services.validate_polygon_id(bad)

    def test_difficulty_and_tags(self):
        self.assertEqual(services.validate_difficulty("Easy"), "easy")
        with self.assertRaises(services.ValidationError):
            services.validate_difficulty("impossible")
        self.assertEqual(services.validate_tags(["math", " Math ", "", "greedy"]), ["math", "greedy"])
        with self.assertRaises(services.ValidationError):
            services.validate_tags(["math"])


# ------------------------------------------------------------ fetch + DB

class FetchAndDatabaseTests(NoRedisMixin, TestCase):
    def fetch(self, **kw):
        return services.fetch_problem("1001", force_refresh=True, api=fake_api(**kw)).bundle

    def test_fetch_bundle(self):
        b = self.fetch()
        self.assertEqual(b["title"], "Sum of Two")
        self.assertEqual((b["sample_count"], b["regular_count"]), (3, 10))
        self.assertEqual(b["statement_source"], "package")
        self.assertNotIn("<script", b["problem_statement"])
        self.assertEqual(b["solution"]["name"], "main.cpp")
        self.assertEqual(b["time_limit"], 2000)
        self.assertFalse(b["cached"])  # Redis is down in this test: still works

    def test_fetch_falls_back_to_statements_without_package(self):
        b = self.fetch(with_package=False)
        self.assertEqual(b["statement_source"], "statements")
        self.assertIn("$a$", b["problem_statement"])
        self.assertTrue(any("package" in w for w in b["warnings"]))

    def test_fetch_warns_on_missing_solution_and_tests(self):
        b = self.fetch(with_solution=False, tests=[])
        self.assertIsNone(b["solution"])
        self.assertTrue(any("solution" in w for w in b["warnings"]))
        self.assertTrue(any("no tests" in w.lower() for w in b["warnings"]))

    def test_migrate_problem_create_then_update(self):
        b = self.fetch()
        p, created = services.migrate_problem_to_db(b, "easy", ["math", "implementation"])
        self.assertTrue(created)
        self.assertEqual(p.slug, "sum-of-two")
        self.assertEqual(sorted(t.tag_name for t in p.extra_tags.all()), ["implementation", "math"])
        self.assertEqual(p.sample_test_cases.count(), 3)
        self.assertIn("a+b", p.reference_solution)
        p2, created2 = services.migrate_problem_to_db(b, "hard", ["math", "dp"])
        self.assertFalse(created2)
        self.assertEqual(p2.pk, p.pk)
        self.assertEqual(Problem.objects.count(), 1)
        self.assertEqual(SampleTestCase.objects.filter(problem=p).count(), 3)
        self.assertEqual(sorted(t.tag_name for t in p2.extra_tags.all()), ["dp", "math"])

    def test_same_title_different_problem_gets_unique_slug(self):
        b = self.fetch()
        services.migrate_problem_to_db(b, "easy", ["a", "b"])
        other = dict(b, polygon_id="2002")
        p2, _ = services.migrate_problem_to_db(other, "easy", ["a", "b"])
        self.assertEqual(p2.slug, "sum-of-two-2002")

    def test_migrate_test_cases_replaces_rows(self):
        b = self.fetch()
        p, _ = services.migrate_problem_to_db(b, "easy", ["a", "b"])
        self.assertEqual(services.migrate_test_cases_to_db(p, b), 13)
        row = ProblemTestCase.objects.get(problem=p, order=2)
        self.assertEqual((row.input, row.output, row.is_sample), ("2 20", "22", True))
        fewer = dict(b, tests=b["tests"][:5])
        services.migrate_test_cases_to_db(p, fewer)
        self.assertEqual(ProblemTestCase.objects.filter(problem=p).count(), 5)
        p.refresh_from_db()
        self.assertIsNotNone(p.test_cases_migrated_at)

    def test_db_preview_is_truncated(self):
        big = make_tests(1, 0)
        big[0]["input"] = "x" * 1000
        b = self.fetch(tests=big)
        p, _ = services.migrate_problem_to_db(b, "easy", ["a", "b"])
        services.migrate_test_cases_to_db(p, b)
        self.assertEqual(len(ProblemTestCase.objects.get(problem=p).input), services.DB_TEST_PREVIEW_CHARS)


# ---------------------------------------------------------------- storage

class StoragePathTests(TestCase):
    def test_paths(self):
        self.assertEqual(input_path(42, 1), "test_cases/42/1")
        self.assertEqual(output_path(42, 1), "test_cases/42/1.a")
        self.assertEqual(input_path("595374", 10), "test_cases/595374/10")


class FlakyStorage(LocalStorage):
    def __init__(self, root, fail_on):
        super().__init__(root)
        self.fail_on = fail_on

    def upload(self, path, data):
        if path in self.fail_on:
            raise StorageError(f"simulated failure for {path}")
        super().upload(path, data)


class UploadTests(NoRedisMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.bundle = services.fetch_problem("1001", force_refresh=True, api=fake_api()).bundle
        self.problem, _ = services.migrate_problem_to_db(self.bundle, "easy", ["a", "b"])

    def test_upload_layout_and_verification(self):
        storage = LocalStorage(self.root)
        storage.upload(f"test_cases/{self.problem.pk}/01", b"old zero-padded file")  # legacy layout
        report = services.upload_test_cases_to_storage(self.problem, self.bundle, storage)
        self.assertTrue(report.ok)
        self.assertEqual(len(report.uploaded_tests), 13)
        self.assertIn(f"test_cases/{self.problem.pk}/01", report.stale_deleted)
        paths = [f["path"] for f in report.verification["files"]]
        self.assertEqual(paths[:4], [f"test_cases/{self.problem.pk}/1", f"test_cases/{self.problem.pk}/1.a",
                                     f"test_cases/{self.problem.pk}/2", f"test_cases/{self.problem.pk}/2.a"])
        self.assertEqual(len(paths), 26)
        self.assertEqual(storage.read(f"test_cases/{self.problem.pk}/3.a"), b"33\n")
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.storage_file_count, 26)
        pair = services.read_test_pair(self.problem, storage, 4)
        self.assertEqual((pair["input"], pair["output"]), ("4 40\n", "44\n"))

    def test_partial_failure_is_reported_honestly(self):
        bad = output_path(self.problem.pk, 7)
        storage = FlakyStorage(self.root, {bad})
        report = services.upload_test_cases_to_storage(self.problem, self.bundle, storage)
        self.assertFalse(report.ok)
        self.assertEqual([n for n, _ in report.failed_tests], [7])
        self.assertIn(bad, report.verification["missing"])
        self.problem.refresh_from_db()
        self.assertIsNone(self.problem.storage_uploaded_at)

    def test_verify_detects_missing_files(self):
        storage = LocalStorage(self.root)
        services.upload_test_cases_to_storage(self.problem, self.bundle, storage)
        storage.delete(input_path(self.problem.pk, 5))
        ver = services.verify_storage(self.problem, storage, self.bundle)
        self.assertFalse(ver["complete"])
        self.assertEqual(ver["missing"], [input_path(self.problem.pk, 5)])

    def test_s3_provider_with_moto(self):
        try:
            from moto import mock_aws
            import boto3
        except ImportError:
            self.skipTest("moto not installed (pip install -r requirements-dev.txt)")
        from .storage.s3 import S3Storage
        with mock_aws():
            boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="testcases")
            storage = S3Storage("testcases", "AKIA", "secret", region="us-east-1")
            report = services.upload_test_cases_to_storage(self.problem, self.bundle, storage)
            self.assertTrue(report.ok, report.verification)
            self.assertEqual(storage.read(output_path(self.problem.pk, 13)), b"143\n")
            with self.assertRaises(StorageError):
                S3Storage("missing-bucket", "AKIA", "secret", region="us-east-1").check_connection()

    @override_settings(STORAGE_PROVIDER="azure", AZURE_STORAGE_CONNECTION_STRING="", AZURE_CONTAINER_NAME="tc",
                       AZURE_STORAGE_ACCOUNT_URL="", AZURE_TENANT_ID="", AZURE_CLIENT_ID="", AZURE_USERNAME="", AZURE_PASSWORD="")
    def test_factory_reports_missing_config(self):
        from .storage import StorageConfigError, get_storage
        with self.assertRaises(StorageConfigError):
            get_storage()
        with override_settings(STORAGE_PROVIDER="dropbox"), self.assertRaises(StorageConfigError):
            get_storage()


# ------------------------------------------------------------------- views

class ViewTests(NoRedisMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        User = get_user_model()
        self.staff = User.objects.create_superuser(email="staff@example.com", password="pw-12345!", username="staff",
                                                   first_name="S", last_name="T", contact_number="1", college="X",
                                                   graduation_year=2024, gender="OTHER")
        self.client.force_login(self.staff)
        self.session = FakePolygonSession()
        patcher = mock.patch("problems.services.PolygonAPI",
                             side_effect=lambda: PolygonAPI(api_key="k", api_secret="s", session=self.session))
        patcher.start()
        self.addCleanup(patcher.stop)
        s = override_settings(STORAGE_PROVIDER="local", LOCAL_STORAGE_ROOT=self.root)
        s.enable()
        self.addCleanup(s.disable)

    def post(self, **data):
        return self.client.post("/", data)

    def test_login_required(self):
        self.client.logout()
        r = self.client.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/users/login/", r["Location"])

    def test_invalid_problem_id(self):
        r = self.post(action="fetch", problem_id="abc")
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "not a valid Polygon problem ID", status_code=400)

    def test_unknown_problem(self):
        r = self.post(action="fetch", problem_id="999")
        self.assertEqual(r.status_code, 404)

    def test_auth_failure(self):
        self.session.fail = "auth"
        r = self.post(action="fetch", problem_id="1001")
        self.assertEqual(r.status_code, 502)
        self.assertContains(r, "Polygon authentication failed", status_code=502)

    def test_tests_before_problem_is_rejected(self):
        r = self.post(action="migrate_tests", problem_id="1001")
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Migrate the problem to the database first", status_code=400)

    def test_too_few_tags(self):
        r = self.post(action="migrate_problem", problem_id="1001", difficulty="easy", tags=["math"])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Problem.objects.exists())

    def test_full_flow(self):
        r = self.post(action="fetch", problem_id="1001")
        self.assertContains(r, "Sum of Two")
        self.assertContains(r, "3 samples, 10 regular")
        self.assertContains(r, "a+b")  # reference solution visible before DB migration

        r = self.post(action="migrate_problem", problem_id="1001", difficulty="medium", tags=["math", "implementation"])
        self.assertContains(r, "Problem saved to PostgreSQL")
        p = Problem.objects.get(polygon_id="1001")
        self.assertEqual(p.difficulty, "medium")
        self.assertEqual(ProblemTag.objects.count(), 2)

        r = self.post(action="migrate_tests", problem_id="1001")
        self.assertContains(r, "Saved 13 rows")
        self.assertEqual(ProblemTestCase.objects.filter(problem=p).count(), 13)

        r = self.post(action="upload_storage", problem_id="1001")
        self.assertContains(r, "Uploaded to cloud storage")
        self.assertContains(r, f"test_cases/{p.pk}/13.a")

        r = self.post(action="verify_storage", problem_id="1001")
        self.assertContains(r, "Storage verified")

        r = self.post(action="view_pair", problem_id="1001", test_number="2")
        self.assertContains(r, f"test_cases/{p.pk}/2.a")

    def test_health_endpoint_hides_secrets(self):
        with override_settings(POLYGON_API_KEY="super-secret-key", POLYGON_API_SECRET="super-secret-value"):
            r = self.client.get("/health/")
        self.assertNotContains(r, "super-secret", status_code=r.status_code)
        self.assertTrue(r.json()["components"]["database"]["ok"])


# ---------------------------------------------------------- custom checker

class CustomCheckerSession(FakePolygonSession):
    """Problem whose checker is a custom testlib checker stored on Polygon."""

    CHECKER = '#include "testlib.h"\nint main(int argc, char* argv[]) { return testlib_ok(); }\n'
    TESTLIB = "inline int testlib_ok() { return 0; }\n"

    def __init__(self, with_testlib=True, **kw):
        super().__init__(**kw)
        self.with_testlib = with_testlib

    def post(self, url, data=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        if method == "problem.checker":
            self.calls.append(method)
            return self.ok("check.cpp")
        if method == "problem.viewFile":
            self.calls.append(method)
            if data["type"] == "source" and data["name"] == "check.cpp":
                return FakeResponse(self.CHECKER)
            if data["type"] == "resource" and data["name"] == "testlib.h" and self.with_testlib:
                return FakeResponse(self.TESTLIB)
            return self.failed("name: file not found")
        return super().post(url, data, timeout)


class CustomCheckerTests(NoRedisMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def run_upload(self, **kw):
        api = PolygonAPI(api_key="k", api_secret="s", session=CustomCheckerSession(**kw))
        bundle = services.fetch_problem("1001", force_refresh=True, api=api).bundle
        self.assertEqual((bundle["checker_type"], bundle["custom_checker"]), ("custom", "check.cpp"))
        problem, _ = services.migrate_problem_to_db(bundle, "easy", ["a", "b"])
        return problem, services.upload_test_cases_to_storage(problem, bundle, LocalStorage(self.root), api=api)

    def test_testlib_is_downloaded_and_checker_compiles(self):
        if not shutil.which("g++"):
            self.skipTest("g++ not installed")
        problem, report = self.run_upload()
        self.assertTrue(report.ok)
        self.assertTrue(report.checker_file.startswith(f"test_cases/{problem.pk}/custom_checker"))
        self.assertFalse(report.checker_file.endswith(".cpp"))
        self.assertIsNone(report.checker_warning)

    def test_falls_back_to_source_with_clear_note(self):
        problem, report = self.run_upload(with_testlib=False)
        self.assertTrue(report.ok)  # tests themselves uploaded fine
        self.assertEqual(report.checker_file, f"test_cases/{problem.pk}/custom_checker.cpp")
        self.assertIn("uploaded as source", report.checker_warning)
