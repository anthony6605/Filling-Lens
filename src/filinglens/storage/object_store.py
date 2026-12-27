"""Object storage helpers (RustFS locally, S3 on AWS) through boto3."""

from __future__ import annotations

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from filinglens.config import Settings, get_settings


def s3_client(settings: Settings | None = None) -> BaseClient:
    """RustFS (or any S3-compatible endpoint) with its keys, or real S3 when the endpoint is
    empty. Empty keys mean boto3's default credentials: on AWS, the server's IAM role."""
    s = settings or get_settings()
    keys = {}
    if s.s3_access_key is not None and s.s3_secret_key is not None:
        keys = {
            "aws_access_key_id": s.s3_access_key.get_secret_value(),
            "aws_secret_access_key": s.s3_secret_key.get_secret_value(),
        }
    # path-style URLs for RustFS; AWS S3 picks virtual-hosted URLs itself
    style = "path" if s.s3_endpoint_url else "auto"
    return boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint_url,  # None -> real AWS S3
        region_name=s.s3_region,
        config=Config(s3={"addressing_style": style}, retries={"max_attempts": 5}),
        **keys,
    )


def ensure_bucket(settings: Settings | None = None, client: BaseClient | None = None) -> bool:
    """Create the bucket if missing. Returns True if it was created."""
    s = settings or get_settings()
    c = client or s3_client(s)
    try:
        c.head_bucket(Bucket=s.s3_bucket)
        return False
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket", "NotFound"):
            raise
    c.create_bucket(Bucket=s.s3_bucket)
    return True


def object_exists(
    key: str, settings: Settings | None = None, client: BaseClient | None = None
) -> bool:
    s = settings or get_settings()
    c = client or s3_client(s)
    try:
        c.head_object(Bucket=s.s3_bucket, Key=key)
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


class ObjectStore:
    """Small wrapper around one bucket: bytes in, bytes out, with string metadata."""

    def __init__(self, settings: Settings | None = None, client: BaseClient | None = None):
        self.settings = settings or get_settings()
        self.bucket = self.settings.s3_bucket
        self.client = client or s3_client(self.settings)

    def head(self, key: str) -> dict[str, str] | None:
        """User metadata of the object, or None if it doesn't exist."""
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return dict(r.get("Metadata", {}))

    def exists(self, key: str) -> bool:
        return self.head(key) is not None

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            Metadata=metadata or {},
        )

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
