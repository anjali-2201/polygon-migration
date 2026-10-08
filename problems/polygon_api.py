"""
Thin client for the Polygon API (https://polygon.codeforces.com/api/).

Every call is signed as documented by Polygon:

    apiSig = rand + sha512(f"{rand}/{method}?{sorted params}#{secret}")

Only *read* methods are used; the client never changes anything on Polygon
(apart from optionally refreshing an expired working copy).

Errors are raised as ``PolygonAPIError`` (or a subclass) whose message is safe
to show to users; the API key/secret never appear in messages or logs.
"""
import hashlib
import io
import logging
import os
import random
import re
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import time
import zipfile

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class PolygonAPIError(Exception):
    """Generic Polygon failure; message is user-safe."""


class PolygonAuthError(PolygonAPIError):
    """API key / secret rejected."""


class PolygonNotFoundError(PolygonAPIError):
    """Problem does not exist or this API key has no access to it."""


class PolygonConfigError(PolygonAPIError):
    """POLYGON_API_KEY / POLYGON_API_SECRET missing."""


def _classify_failure(method, comment):
    """Map Polygon's FAILED 'comment' to a specific exception."""
    comment = (comment or "").strip()
    lower = comment.lower()
    if lower.startswith(("apikey", "apisig", "time")) or "api key" in lower or "signature" in lower:
        return PolygonAuthError(
            "Polygon rejected the API credentials. Check POLYGON_API_KEY and POLYGON_API_SECRET in .env "
            f"(Polygon said: {comment})."
        )
    if lower.startswith("problemid") or "problem not found" in lower or "no access" in lower:
        return PolygonNotFoundError(
            "Polygon could not find this problem or your API key has no access to it "
            f"(Polygon said: {comment})."
        )
    return PolygonAPIError(f"Polygon API error in {method}: {comment or 'unknown error'}")


class PolygonAPI:
    DEFAULT_API_URL = "https://polygon.codeforces.com/api/"

    def __init__(self, api_key=None, api_secret=None, timeout=None, session=None):
        self.API_URL = (getattr(settings, "POLYGON_API_URL", "") or self.DEFAULT_API_URL).rstrip("/") + "/"
        self.api_key = api_key if api_key is not None else settings.POLYGON_API_KEY
        self.api_secret = api_secret if api_secret is not None else settings.POLYGON_API_SECRET
        if not self.api_key or not self.api_secret:
            raise PolygonConfigError(
                "Polygon credentials are not configured. Set POLYGON_API_KEY and POLYGON_API_SECRET in .env "
                "and restart the server."
            )
        self.timeout = timeout or getattr(settings, "POLYGON_API_TIMEOUT", 60)
        self.session = session or requests.Session()
        self.last_checker_note = None

    def __repr__(self):  # never leak credentials through repr()/logging
        return "<PolygonAPI>"

    # ------------------------------------------------------------------ core

    def _generate_api_sig(self, method_name, params):
        """Add apiKey/time to ``params`` (in place) and return the apiSig."""
        params["apiKey"] = self.api_key
        params["time"] = int(time.time())
        param_str = "&".join(f"{k}={v}" for k, v in sorted((str(k), str(v)) for k, v in params.items()))
        rand = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
        digest = hashlib.sha512(f"{rand}/{method_name}?{param_str}#{self.api_secret}".encode("utf-8")).hexdigest()
        return rand + digest

    def _post(self, method_name, params):
        data = dict(params or {})
        data["apiSig"] = self._generate_api_sig(method_name, data)
        try:
            return self.session.post(f"{self.API_URL}{method_name}", data=data, timeout=self.timeout)
        except requests.Timeout as exc:
            logger.warning("Polygon %s timed out", method_name)
            raise PolygonAPIError(f"Polygon did not respond within {self.timeout}s ({method_name}). Try again.") from exc
        except requests.RequestException as exc:
            logger.warning("Polygon %s network error: %s", method_name, type(exc).__name__)
            raise PolygonAPIError(f"Could not connect to Polygon ({type(exc).__name__}). Check your internet connection.") from exc

    def _make_request(self, method_name, params=None, expect_json=True):
        """
        Call a Polygon method.

        JSON methods return the ``result`` field. Methods that return plain
        text/binary (testInput, testAnswer, viewSolution, package) are called
        with ``expect_json=False`` and return the response text.
        Polygon reports errors as JSON ``{"status": "FAILED", "comment": ...}``
        (often with HTTP 400), so the body is inspected before the status code.
        """
        response = self._post(method_name, params)
        content_type = response.headers.get("Content-Type", "")
        if expect_json or "application/json" in content_type:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("status") == "FAILED":
                logger.warning("Polygon %s FAILED: %s", method_name, payload.get("comment"))
                raise _classify_failure(method_name, payload.get("comment"))
            if expect_json:
                if not isinstance(payload, dict) or payload.get("status") != "OK":
                    logger.warning("Polygon %s returned unexpected body (HTTP %s)", method_name, response.status_code)
                    raise PolygonAPIError(f"Polygon returned an unexpected response for {method_name} (HTTP {response.status_code}).")
                return payload.get("result")
        if response.status_code >= 400:
            raise PolygonAPIError(f"Polygon {method_name} failed with HTTP {response.status_code}.")
        response.encoding = response.encoding or "utf-8"
        return response.text

    def _make_plain_request(self, method_name, params=None):
        return self._make_request(method_name, params, expect_json=False)

    # -------------------------------------------------------------- problem

    def get_problem_info(self, problem_id):
        """problem.info -> {inputFile, outputFile, interactive, timeLimit, memoryLimit}."""
        info = self._make_request("problem.info", {"problemId": problem_id})
        if not isinstance(info, dict):
            raise PolygonAPIError("Polygon returned malformed problem info.")
        return info

    def update_working_copy(self, problem_id):
        """Refresh an expired working copy. Failure is not fatal."""
        try:
            self._make_request("problem.updateWorkingCopy", {"problemId": problem_id})
        except PolygonAuthError:
            raise
        except PolygonAPIError as exc:
            logger.info("updateWorkingCopy skipped: %s", exc)

    def get_statements(self, problem_id):
        """problem.statements -> {lang: {name, legend, input, output, notes, ...}}."""
        result = self._make_request("problem.statements", {"problemId": problem_id})
        return result if isinstance(result, dict) else {}

    def get_checker(self, problem_id):
        try:
            return self._make_request("problem.checker", {"problemId": problem_id}) or ""
        except (PolygonAuthError, PolygonNotFoundError):
            raise
        except PolygonAPIError as exc:
            logger.warning("Could not fetch checker: %s", exc)
            return ""

    def get_custom_checker_info(self, problem_id, checker=None):
        checker = checker if checker is not None else self.get_checker(problem_id)
        if checker and not checker.startswith("std::"):
            return {"name": checker, "type": "custom"}
        return None

    def download_and_extract_package(self, problem_id, package_type="standard"):
        """
        Download the newest READY package and return the English problem.html
        content. Raises PolygonAPIError if no package has been built.
        """
        packages = self._make_request("problem.packages", {"problemId": problem_id}) or []
        ready = [p for p in packages if p.get("state", "READY") == "READY" and p.get("type") in (package_type, "linux", "windows")]
        if not ready:
            raise PolygonAPIError("No built package found on Polygon (Package -> Create package).")
        latest = max(ready, key=lambda p: p.get("revision", 0))
        response = self._post("problem.package", {
            "problemId": problem_id, "packageId": latest["id"], "type": latest.get("type", package_type),
        })
        if not response.content.startswith(b"PK"):
            raise PolygonAPIError("Polygon did not return a valid package ZIP.")
        with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
            html_files = [n for n in zf.namelist() if n.endswith("problem.html")]
            if not html_files:
                raise PolygonAPIError("problem.html not found in the package.")
            preferred = next((n for n in html_files if "english" in n.lower()), html_files[0])
            return zf.read(preferred).decode("utf-8", errors="replace")

    # ------------------------------------------------------------ solutions

    def get_solutions(self, problem_id):
        return self._make_request("problem.solutions", {"problemId": problem_id}) or []

    def get_main_solution(self, problem_id):
        """
        Return {'name', 'language', 'source'} for the main correct solution
        (tag MA), falling back to any correct (OK) solution. None if absent.
        """
        solutions = self.get_solutions(problem_id)
        if not solutions:
            return None
        chosen = (next((s for s in solutions if s.get("tag") == "MA"), None)
                  or next((s for s in solutions if s.get("tag") == "OK"), None)
                  or solutions[0])
        source = self._make_plain_request("problem.viewSolution", {"problemId": problem_id, "name": chosen["name"]})
        return {"name": chosen["name"], "language": chosen.get("sourceType", ""), "tag": chosen.get("tag", ""), "source": source}

    # ---------------------------------------------------------------- tests

    def get_test_cases(self, problem_id, testset="tests"):
        """problem.tests metadata (no inputs)."""
        tests = self._make_request("problem.tests", {"problemId": problem_id, "testset": testset, "noInputs": "true"})
        if not isinstance(tests, list):
            raise PolygonAPIError("Polygon returned malformed test list.")
        return tests

    def get_all_test_cases(self, problem_id, testset="tests"):
        """
        Return every test with its full input and expected output:
            [{'index', 'manual', 'is_sample', 'description', 'input', 'output'}, ...]
        sorted by Polygon index. Raises if any input/answer cannot be fetched,
        rather than silently migrating empty files.
        """
        tests = sorted(self.get_test_cases(problem_id, testset), key=lambda t: int(t["index"]))
        logger.info("Fetching %d tests for problem %s", len(tests), problem_id)
        result = []
        for t in tests:
            idx = int(t["index"])
            params = {"problemId": problem_id, "testset": testset, "testIndex": idx}
            try:
                test_input = self._make_plain_request("problem.testInput", params)
                test_output = self._make_plain_request("problem.testAnswer", params)
            except PolygonAPIError as exc:
                raise PolygonAPIError(f"Could not fetch input/answer for test {idx}: {exc}") from exc
            result.append({
                "index": idx,
                "manual": bool(t.get("manual", False)),
                "is_sample": bool(t.get("useInStatements", False)),
                "description": t.get("description", "") or "",
                "input": test_input or "",
                "output": test_output or "",
            })
        return result

    # ------------------------------------------------------- custom checker

    def fetch_custom_checker_file(self, problem_id, checker_name):
        for ftype, name in (("source", checker_name), ("resource", checker_name), ("source", checker_name + ".cpp")):
            try:
                return self._make_plain_request("problem.viewFile", {"problemId": problem_id, "type": ftype, "name": name})
            except PolygonAPIError:
                continue
        return None

    def fetch_checker_headers(self, problem_id, source_code, work_dir):
        """
        Download the local headers a checker includes with quotes
        (e.g. ``#include "testlib.h"``) from the problem's resource files on
        Polygon into ``work_dir`` so g++ can find them. Returns missing names.
        """
        missing = []
        for name in sorted(set(re.findall(r'#\s*include\s*"([^"]+)"', source_code or ""))):
            safe = os.path.basename(name)
            try:
                content = self._make_plain_request("problem.viewFile", {"problemId": problem_id, "type": "resource", "name": safe})
            except PolygonAPIError:
                missing.append(safe)
                continue
            with open(os.path.join(work_dir, safe), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
        return missing

    def compile_custom_checker(self, source_code, work_dir):
        """Compile a testlib checker with g++. Returns binary path or None (reason in self.last_checker_note)."""
        self.last_checker_note = None
        gpp = shutil.which("g++")
        if not gpp:
            self.last_checker_note = "g++ is not installed, so the checker was uploaded as source code"
            logger.info("g++ not found; custom checker will be uploaded as source")
            return None
        os.makedirs(work_dir, exist_ok=True)
        src = os.path.join(work_dir, "custom_checker.cpp")
        binary = os.path.join(work_dir, "custom_checker" + (".exe" if sys.platform.startswith("win") else ""))
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(source_code)
        try:
            proc = subprocess.run([gpp, "-std=gnu++17", "-O2", "-I", work_dir, "-o", binary, src],
                                  capture_output=True, text=True, cwd=work_dir, timeout=60)
        except (subprocess.TimeoutExpired, OSError) as exc:
            self.last_checker_note = f"checker compilation failed ({type(exc).__name__}); uploaded as source code"
            logger.warning("Checker compilation failed: %s", exc)
            return None
        if proc.returncode != 0:
            self.last_checker_note = "checker did not compile (see logs/project.log); uploaded as source code"
            logger.warning("Checker compilation failed: %s", proc.stderr[-2000:])
            return None
        os.chmod(binary, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)
        return binary

    def build_custom_checker_artifact(self, problem_id, checker_name):
        """
        Return (filename, bytes) for the custom checker: compiled binary if g++
        is available, else the source. None if the source cannot be fetched.
        """
        source = self.fetch_custom_checker_file(problem_id, checker_name)
        if not source:
            return None
        work_dir = getattr(settings, "CUSTOM_CHECKER_DIR", None)
        tmp = None
        if not work_dir:
            tmp = tempfile.mkdtemp()
            work_dir = tmp
        try:
            os.makedirs(work_dir, exist_ok=True)
            missing = self.fetch_checker_headers(problem_id, source, work_dir)
            if missing:
                logger.warning("Checker headers not found on Polygon: %s", ", ".join(missing))
            binary = self.compile_custom_checker(source, work_dir)
            if binary:
                with open(binary, "rb") as fh:
                    return os.path.basename(binary), fh.read()
            return "custom_checker.cpp", source.encode("utf-8")
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
