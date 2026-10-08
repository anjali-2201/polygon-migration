"""
S3-compatible provider: AWS S3, Cloudflare R2 and MinIO all speak the S3 API.

Environment variables:
    S3_BUCKET_NAME          bucket to write into (required)
    S3_ACCESS_KEY_ID        access key (required)
    S3_SECRET_ACCESS_KEY    secret key (required)
    S3_REGION               e.g. us-east-1 (AWS) or "auto" (R2)
    S3_ENDPOINT_URL         leave empty for AWS; set for R2/MinIO, e.g.
                            https://<account_id>.r2.cloudflarestorage.com
"""
from __future__ import annotations

import logging

from .base import StorageAuthError, StorageConfigError, StorageError, StoredFile, TestCaseStorage

logger = logging.getLogger(__name__)


class S3Storage(TestCaseStorage):
    name = "s3"

    def __init__(self, bucket, access_key_id, secret_access_key, region=None, endpoint_url=None):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover
            raise StorageConfigError("boto3 is not installed. Run: pip install -r requirements.txt") from exc
        missing = [n for n, v in (("S3_BUCKET_NAME", bucket), ("S3_ACCESS_KEY_ID", access_key_id),
                                  ("S3_SECRET_ACCESS_KEY", secret_access_key)) if not v]
        if missing:
            raise StorageConfigError(f"S3 storage is not configured. Missing: {', '.join(missing)}.")
        self.bucket = bucket
        self.endpoint_url = endpoint_url or None
        self._client = boto3.client(
            "s3",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region or None,
            endpoint_url=self.endpoint_url,
            config=Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 3}),
        )

    def describe(self):
        where = self.endpoint_url or "AWS S3"
        return f'S3-compatible storage ({where}), bucket "{self.bucket}"'

    def _wrap(self, exc, action):
        from botocore.exceptions import ClientError, NoCredentialsError
        logger.error("S3 %s failed: %s", action, type(exc).__name__)
        if isinstance(exc, NoCredentialsError):
            return StorageAuthError("S3 credentials are missing.")
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied", "403", "401"):
                return StorageAuthError("S3 rejected the credentials (check S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY and bucket permissions).")
            if code == "NoSuchBucket" or (code == "404" and action == "connection check"):
                return StorageConfigError(f'Bucket "{self.bucket}" does not exist.')
            if code in ("NoSuchKey", "404"):
                return StorageError(f"S3 {action}: file not found.")
            return StorageError(f"S3 {action} failed ({code}).")
        return StorageError(f"S3 {action} failed: could not reach the storage endpoint ({type(exc).__name__}).")

    def check_connection(self):
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception as exc:
            raise self._wrap(exc, "connection check") from exc

    def upload(self, path, data):
        try:
            self._client.put_object(Bucket=self.bucket, Key=path, Body=data, ContentType="text/plain; charset=utf-8")
        except Exception as exc:
            raise self._wrap(exc, f"upload of {path}") from exc

    def list(self, prefix):
        files = []
        try:
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                files.extend(StoredFile(o["Key"], o["Size"]) for o in page.get("Contents", []))
        except Exception as exc:
            raise self._wrap(exc, "listing") from exc
        return files

    def read(self, path):
        try:
            return self._client.get_object(Bucket=self.bucket, Key=path)["Body"].read()
        except Exception as exc:
            raise self._wrap(exc, f"download of {path}") from exc

    def delete(self, path):
        try:
            self._client.delete_object(Bucket=self.bucket, Key=path)
        except Exception as exc:
            raise self._wrap(exc, f"delete of {path}") from exc
