"""Object storage helpers (RustFS locally, S3 on AWS) through boto3."""

from __future__ import annotations

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from filinglens.config import Settings, get_settings


def s3_client(settings: Settings | None = None) -> BaseClient:
    s = settings or get_settings()
    return boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint_url or None,  # None -> real AWS S3
        aws_access_key_id=s.s3_access_key.get_secret_value(),
        aws_secret_access_key=s.s3_secret_key.get_secret_value(),
        region_name=s.s3_region,
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 5}),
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
