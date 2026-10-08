"""
Storage factory. The rest of the app calls ``get_storage()`` and never imports
a provider module directly, so the provider is chosen by STORAGE_PROVIDER.
"""
from django.conf import settings

from .base import (  # noqa: F401  (re-exported)
    StorageAuthError,
    StorageConfigError,
    StorageError,
    StoredFile,
    TestCaseStorage,
    input_path,
    output_path,
    problem_prefix,
)

SUPPORTED_PROVIDERS = ("azure", "s3", "r2", "minio", "local")


def get_storage() -> TestCaseStorage:
    """Build the configured storage backend. Raises StorageConfigError if misconfigured."""
    provider = (getattr(settings, "STORAGE_PROVIDER", "") or "").strip().lower()

    if provider == "azure":
        from .azure_blob import AzureBlobStorage
        return AzureBlobStorage(
            container_name=settings.AZURE_CONTAINER_NAME,
            connection_string=settings.AZURE_STORAGE_CONNECTION_STRING,
            account_url=settings.AZURE_STORAGE_ACCOUNT_URL,
            tenant_id=settings.AZURE_TENANT_ID,
            client_id=settings.AZURE_CLIENT_ID,
            username=settings.AZURE_USERNAME,
            password=settings.AZURE_PASSWORD,
        )
    if provider in ("s3", "r2", "minio"):
        from .s3 import S3Storage
        return S3Storage(
            bucket=settings.S3_BUCKET_NAME,
            access_key_id=settings.S3_ACCESS_KEY_ID,
            secret_access_key=settings.S3_SECRET_ACCESS_KEY,
            region=settings.S3_REGION,
            endpoint_url=settings.S3_ENDPOINT_URL,
        )
    if provider == "local":
        from .local import LocalStorage
        return LocalStorage(settings.LOCAL_STORAGE_ROOT)

    raise StorageConfigError(
        f'STORAGE_PROVIDER="{provider}" is not supported. Use one of: {", ".join(SUPPORTED_PROVIDERS)}.'
    )
