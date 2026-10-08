"""
Azure Blob Storage provider.

Two ways to authenticate (pick one in .env):

1. ``AZURE_STORAGE_CONNECTION_STRING`` (recommended; Azure Portal ->
   Storage account -> Security + networking -> Access keys -> Connection string).
2. ``AZURE_STORAGE_ACCOUNT_URL`` + ``AZURE_TENANT_ID`` + ``AZURE_CLIENT_ID`` +
   ``AZURE_USERNAME`` + ``AZURE_PASSWORD`` (the original starter-code method;
   does not work for accounts with MFA).
"""
from __future__ import annotations

import logging

from .base import StorageAuthError, StorageConfigError, StorageError, StoredFile, TestCaseStorage

logger = logging.getLogger(__name__)


class AzureBlobStorage(TestCaseStorage):
    name = "azure"

    def __init__(self, container_name, connection_string=None, account_url=None,
                 tenant_id=None, client_id=None, username=None, password=None):
        try:
            from azure.core.exceptions import AzureError  # noqa: F401
            from azure.storage.blob import BlobServiceClient
        except ImportError as exc:  # pragma: no cover
            raise StorageConfigError("azure-storage-blob is not installed. Run: pip install -r requirements.txt") from exc

        if not container_name:
            raise StorageConfigError("AZURE_CONTAINER_NAME is not set.")
        self.container_name = container_name

        if connection_string:
            try:
                service = BlobServiceClient.from_connection_string(connection_string)
            except ValueError as exc:
                raise StorageConfigError("AZURE_STORAGE_CONNECTION_STRING is malformed.") from exc
        elif account_url and tenant_id and client_id and username and password:
            from azure.identity import UsernamePasswordCredential
            credential = UsernamePasswordCredential(
                tenant_id=tenant_id, client_id=client_id, username=username, password=password,
            )
            service = BlobServiceClient(account_url=account_url, credential=credential)
        else:
            raise StorageConfigError(
                "Azure storage is not configured. Set AZURE_STORAGE_CONNECTION_STRING "
                "(recommended) or all of AZURE_STORAGE_ACCOUNT_URL, AZURE_TENANT_ID, "
                "AZURE_CLIENT_ID, AZURE_USERNAME, AZURE_PASSWORD; plus AZURE_CONTAINER_NAME."
            )
        self._service = service
        self._container = service.get_container_client(container_name)

    def describe(self):
        return f'Azure Blob Storage, account "{self._service.account_name}", container "{self.container_name}"'

    def _wrap(self, exc, action):
        from azure.core.exceptions import ClientAuthenticationError, HttpResponseError, ResourceNotFoundError
        logger.error("Azure %s failed: %s", action, type(exc).__name__)
        if isinstance(exc, ClientAuthenticationError) or getattr(exc, "status_code", None) in (401, 403):
            return StorageAuthError("Azure rejected the storage credentials. Check AZURE_STORAGE_CONNECTION_STRING.")
        if isinstance(exc, ResourceNotFoundError):
            code = getattr(exc, "error_code", "") or ""
            if "Container" in str(code):
                return StorageConfigError(f'Azure container "{self.container_name}" does not exist. Create it in the Azure Portal.')
            return StorageError(f"Azure {action}: file not found.")
        if isinstance(exc, HttpResponseError):
            return StorageError(f"Azure {action} failed (HTTP {exc.status_code}).")
        return StorageError(f"Azure {action} failed: could not reach the storage account ({type(exc).__name__}).")

    def check_connection(self):
        try:
            self._container.get_container_properties()
        except Exception as exc:
            raise self._wrap(exc, "connection check") from exc

    def upload(self, path, data):
        try:
            self._container.upload_blob(name=path, data=data, overwrite=True)
        except Exception as exc:
            raise self._wrap(exc, f"upload of {path}") from exc

    def list(self, prefix):
        try:
            return [StoredFile(b.name, b.size) for b in self._container.list_blobs(name_starts_with=prefix)]
        except Exception as exc:
            raise self._wrap(exc, "listing") from exc

    def read(self, path):
        try:
            return self._container.download_blob(path).readall()
        except Exception as exc:
            raise self._wrap(exc, f"download of {path}") from exc

    def delete(self, path):
        from azure.core.exceptions import ResourceNotFoundError
        try:
            self._container.delete_blob(path)
        except ResourceNotFoundError:
            pass
        except Exception as exc:
            raise self._wrap(exc, f"delete of {path}") from exc
