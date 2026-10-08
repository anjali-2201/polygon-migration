"""
Deprecated: Azure code now lives in problems/storage/azure_blob.py behind the
provider-neutral TestCaseStorage interface (problems/storage/base.py).
This module is kept only so old imports keep working.
"""
from .storage.azure_blob import AzureBlobStorage  # noqa: F401
