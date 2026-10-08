"""
Provider-agnostic storage interface for test-case files.

The migration flow only talks to ``TestCaseStorage``. Each cloud provider
(Azure Blob Storage, S3-compatible, ...) implements the small set of
primitive operations below, so switching provider is a configuration change
(``STORAGE_PROVIDER`` in ``.env``) rather than a rewrite of the migration code.

Required file layout (see the assignment):

    test_cases/{problem_id}/{test_number}      # input
    test_cases/{problem_id}/{test_number}.a    # expected output
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

ROOT_PREFIX = "test_cases"


class StorageError(Exception):
    """Base class for storage failures. Messages are safe to show to users."""


class StorageConfigError(StorageError):
    """Storage is not configured correctly (missing/invalid env variables)."""


class StorageAuthError(StorageError):
    """Credentials were rejected by the storage provider."""


@dataclass(frozen=True)
class StoredFile:
    path: str
    size: int


def problem_prefix(problem_id) -> str:
    """Folder that holds every file of one problem, with trailing slash."""
    return f"{ROOT_PREFIX}/{problem_id}/"


def input_path(problem_id, test_number: int) -> str:
    """Path of the input file for test ``test_number`` (1-based, no padding)."""
    return f"{ROOT_PREFIX}/{problem_id}/{int(test_number)}"


def output_path(problem_id, test_number: int) -> str:
    """Path of the expected-output file for test ``test_number``."""
    return f"{input_path(problem_id, test_number)}.a"


class TestCaseStorage(ABC):
    """Minimal interface every storage provider must implement."""

    #: Short machine name, e.g. "azure", "s3", "local".
    name = "base"

    @abstractmethod
    def describe(self) -> str:
        """Human-readable target (e.g. 'Azure container "testcases"'). No secrets."""

    @abstractmethod
    def check_connection(self) -> None:
        """Raise StorageError if the target cannot be reached / authenticated."""

    @abstractmethod
    def upload(self, path: str, data: bytes) -> None:
        """Create or overwrite ``path`` with ``data``. Raise StorageError on failure."""

    @abstractmethod
    def list(self, prefix: str) -> list[StoredFile]:
        """List files whose path starts with ``prefix``."""

    @abstractmethod
    def read(self, path: str) -> bytes:
        """Return the content of ``path``. Raise StorageError if missing."""

    @abstractmethod
    def delete(self, path: str) -> None:
        """Delete ``path`` (no error if it does not exist)."""

    # Convenience helpers built on the primitives -------------------------

    def upload_test_case(self, problem_id, test_number: int, input_data: str, output_data: str) -> tuple[str, str]:
        in_path = input_path(problem_id, test_number)
        out_path = output_path(problem_id, test_number)
        self.upload(in_path, input_data.encode("utf-8"))
        self.upload(out_path, output_data.encode("utf-8"))
        return in_path, out_path

    def list_problem_files(self, problem_id) -> list[StoredFile]:
        return sorted(self.list(problem_prefix(problem_id)), key=lambda f: _natural_key(f.path))


def _natural_key(path: str):
    """Sort 'test_cases/7/2' before 'test_cases/7/10', and N before N.a."""
    name = path.rsplit("/", 1)[-1]
    base, _, ext = name.partition(".")
    return (0, int(base), ext) if base.isdigit() else (1, name, "")
