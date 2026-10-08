"""
Local-folder provider. For development and automated tests only: it is NOT
cloud storage and does not satisfy the assignment's cloud requirement.
"""
from __future__ import annotations

import os
from pathlib import Path

from .base import StorageConfigError, StorageError, StoredFile, TestCaseStorage


class LocalStorage(TestCaseStorage):
    name = "local"

    def __init__(self, root):
        if not root:
            raise StorageConfigError("LOCAL_STORAGE_ROOT is not set.")
        self.root = Path(root).resolve()

    def describe(self):
        return f'Local folder "{self.root}" (development only)'

    def _full(self, path):
        full = (self.root / path).resolve()
        if self.root not in full.parents and full != self.root:
            raise StorageError("Invalid storage path.")
        return full

    def check_connection(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageConfigError(f"Cannot create local storage folder: {exc.strerror}") from exc

    def upload(self, path, data):
        full = self._full(path)
        try:
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(data)
        except OSError as exc:
            raise StorageError(f"Local write of {path} failed: {exc.strerror}") from exc

    def list(self, prefix):
        base = self._full(prefix.rstrip("/")) if prefix.rstrip("/") else self.root
        if not base.exists():
            return []
        out = []
        for dirpath, _, names in os.walk(base):
            for n in names:
                p = Path(dirpath) / n
                out.append(StoredFile(p.relative_to(self.root).as_posix(), p.stat().st_size))
        return [f for f in out if f.path.startswith(prefix)]

    def read(self, path):
        full = self._full(path)
        if not full.is_file():
            raise StorageError(f"File not found: {path}")
        return full.read_bytes()

    def delete(self, path):
        full = self._full(path)
        if full.is_file():
            full.unlink()
