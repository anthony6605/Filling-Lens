from moto import mock_aws

from filinglens.config import Settings
from filinglens.storage.object_store import ensure_bucket, object_exists, s3_client


def _settings() -> Settings:
    # endpoint None -> boto3 talks to "AWS", which moto intercepts.
    return Settings(_env_file=None, s3_endpoint_url=None, s3_bucket="fl-test")


@mock_aws
def test_ensure_bucket_is_idempotent():
    s = _settings()
    c = s3_client(s)
    assert ensure_bucket(s, c) is True
    assert ensure_bucket(s, c) is False


@mock_aws
def test_object_exists():
    s = _settings()
    c = s3_client(s)
    ensure_bucket(s, c)
    assert object_exists("bronze/x.json", s, c) is False
    c.put_object(Bucket="fl-test", Key="bronze/x.json", Body=b"{}")
    assert object_exists("bronze/x.json", s, c) is True
