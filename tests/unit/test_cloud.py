"""Phase 6 helpers (filinglens.cloud): SSM secrets, bucket mirror, releases, Run Command.

AWS is moto; nothing here reaches a real account."""

import io
import shutil
import subprocess
import tarfile
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from pydantic import SecretStr

from filinglens import cloud
from filinglens.cli import build_parser
from filinglens.config import Settings
from filinglens.storage.object_store import s3_client

REGION = "us-east-1"


@pytest.fixture(autouse=True)
def _fake_aws_credentials(monkeypatch):
    for k, v in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": REGION,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _settings(**kw) -> Settings:
    base = {
        "anthropic_api_key": "sk-ant-test",
        "sec_user_agent_name": "Test Owner",
        "sec_user_agent_email": "owner@example.com",
    }
    return Settings(_env_file=None, **{**base, **kw})


# --- settings and the S3 client on AWS


def test_empty_s3_settings_mean_aws_defaults():
    s = Settings(_env_file=None, s3_endpoint_url="", s3_access_key="", s3_secret_key="")
    assert s.s3_endpoint_url is None
    assert s.s3_access_key is None and s.s3_secret_key is None


@mock_aws
def test_s3_client_without_keys_uses_the_default_chain():
    s = Settings(_env_file=None, s3_endpoint_url="", s3_access_key="", s3_secret_key="",
                 s3_bucket="fl-aws")  # fmt: skip
    c = s3_client(s)
    assert c.meta.endpoint_url.startswith("https://s3.")
    assert c.meta.config.s3["addressing_style"] == "auto"
    # no keys passed: boto3's default chain (moto's fake keys here, the instance role on AWS)
    assert c._request_signer._credentials.access_key != "rustfsadmin"
    c.create_bucket(Bucket="fl-aws")
    c.put_object(Bucket="fl-aws", Key="k", Body=b"v")
    assert c.get_object(Bucket="fl-aws", Key="k")["Body"].read() == b"v"


def test_s3_client_with_endpoint_keeps_path_style_and_keys():
    c = s3_client(Settings(_env_file=None, s3_endpoint_url="http://localhost:9020"))
    assert c.meta.endpoint_url == "http://localhost:9020"
    assert c.meta.config.s3["addressing_style"] == "path"
    assert c._request_signer._credentials.access_key == "rustfsadmin"


# --- secrets


@mock_aws
def test_push_secrets_writes_secure_strings_and_skips_empty_values():
    ssm = boto3.client("ssm", region_name=REGION)
    names = cloud.push_secrets(ssm, _settings(smtp_host="", smtp_password=SecretStr("app pw")))
    assert "/filinglens/ANTHROPIC_API_KEY" in names
    assert "/filinglens/SMTP_PASSWORD" in names
    assert "/filinglens/SMTP_HOST" not in names  # empty: not written
    p = ssm.get_parameter(Name="/filinglens/ANTHROPIC_API_KEY", WithDecryption=True)
    assert p["Parameter"]["Type"] == "SecureString"
    assert p["Parameter"]["Value"] == "sk-ant-test"
    # the server reads them all with one call, as deploy.sh does
    got = ssm.get_parameters_by_path(Path="/filinglens/", WithDecryption=True)["Parameters"]
    assert {g["Name"] for g in got} == set(names)


@mock_aws
def test_push_secrets_overwrites_and_returns_names_only():
    ssm = boto3.client("ssm", region_name=REGION)
    cloud.push_secrets(ssm, _settings())
    names = cloud.push_secrets(ssm, _settings(anthropic_api_key="sk-ant-new"))
    assert all("sk-ant" not in n for n in names)
    v = ssm.get_parameter(Name="/filinglens/ANTHROPIC_API_KEY", WithDecryption=True)
    assert v["Parameter"]["Value"] == "sk-ant-new"


@mock_aws
def test_push_secrets_refuses_without_required_settings():
    ssm = boto3.client("ssm", region_name=REGION)
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        cloud.push_secrets(ssm, _settings(anthropic_api_key=""))
    assert ssm.describe_parameters()["Parameters"] == []


@mock_aws
def test_push_secrets_refuses_values_the_server_cannot_quote():
    ssm = boto3.client("ssm", region_name=REGION)
    with pytest.raises(ValueError, match="SMTP_PASSWORD") as e:
        cloud.push_secrets(ssm, _settings(smtp_password=SecretStr("it's")))
    assert "it's" not in str(e.value)  # the value itself is never shown
    assert ssm.describe_parameters()["Parameters"] == []


# --- seed: bucket mirror


@mock_aws
def test_mirror_bucket_copies_metadata_and_is_idempotent():
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="local")
    s3.create_bucket(Bucket="server")
    meta = {"fetched-at": "2026-12-01"}
    s3.put_object(Bucket="local", Key="cache/sec/a.json", Body=b"{}",
                  ContentType="application/json", Metadata=meta)  # fmt: skip
    s3.put_object(Bucket="local", Key="bronze/filings/x.htm.gz", Body=b"x" * 10)
    s3.put_object(Bucket="local", Key="other/ignored.txt", Body=b"no")

    first = cloud.mirror_bucket(s3, "local", s3, "server")
    assert (first.copied, first.skipped, first.bytes_copied) == (2, 0, 12)
    head = s3.head_object(Bucket="server", Key="cache/sec/a.json")
    assert head["Metadata"] == {"fetched-at": "2026-12-01"}
    assert head["ContentType"] == "application/json"
    with pytest.raises(ClientError):
        s3.head_object(Bucket="server", Key="other/ignored.txt")

    again = cloud.mirror_bucket(s3, "local", s3, "server")
    assert (again.copied, again.skipped) == (0, 2)

    s3.put_object(Bucket="local", Key="bronze/filings/x.htm.gz", Body=b"x" * 11)  # changed
    third = cloud.mirror_bucket(s3, "local", s3, "server")
    assert (third.copied, third.skipped) == (1, 1)


@mock_aws
def test_upload_seed_dump(tmp_path: Path):
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="server")
    dump = tmp_path / "seed.dump"
    dump.write_bytes(b"PGDMP" + b"\0" * 100)
    assert cloud.upload_seed_dump(s3, "server", dump) == 105
    assert s3.head_object(Bucket="server", Key=cloud.SEED_DUMP_KEY)["ContentLength"] == 105


# --- releases


def _git(repo: Path, *args: str) -> str:
    git = shutil.which("git") or "git"
    return subprocess.run([git, *args], cwd=repo, check=True,  # noqa: S603 - test repo
                          capture_output=True, text=True).stdout.strip()  # fmt: skip


def test_git_archive_holds_committed_files_only(tmp_path: Path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("hi")
    (tmp_path / "deploy.sh").write_text("#!/bin/bash\n")
    (tmp_path / "deploy.sh").chmod(0o755)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "c")
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=secret")  # never committed

    sha, data = cloud.git_archive("HEAD", repo=tmp_path)
    assert len(sha) == 12 and _git(tmp_path, "rev-parse", "HEAD").startswith(sha)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert set(members) == {"README.md", "deploy.sh"}
    assert members["deploy.sh"].mode & 0o111  # cron runs backup.sh directly


@mock_aws
def test_upload_release_points_current_at_it():
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="server")
    assert cloud.current_release(s3, "server") is None
    key = cloud.upload_release(s3, "server", "abc123def456", b"tgz")
    assert key == "releases/abc123def456.tar.gz"
    assert cloud.current_release(s3, "server") == "abc123def456"
    cloud.upload_release(s3, "server", "0123456789ab", b"tgz2")
    assert cloud.current_release(s3, "server") == "0123456789ab"
    assert s3.get_object(Bucket="server", Key=key)["Body"].read() == b"tgz"  # kept


# --- Run Command


class FakeSSM:
    """send_command / get_command_invocation with a scripted list of statuses."""

    def __init__(self, statuses: list[str]):
        self.statuses = statuses
        self.sent: dict | None = None
        self.polls = 0

    def send_command(self, **kw):
        self.sent = kw
        return {"Command": {"CommandId": "cmd-1"}}

    def get_command_invocation(self, CommandId, InstanceId):  # boto3's argument names
        assert (CommandId, InstanceId) == ("cmd-1", "i-123")
        self.polls += 1
        status = self.statuses.pop(0)
        if status == "missing":
            raise ClientError({"Error": {"Code": "InvocationDoesNotExist"}}, "Get")
        return {"Status": status, "StandardOutputContent": "deployed abc",
                "StandardErrorContent": ""}  # fmt: skip


def test_deploy_runs_the_deploy_command_and_waits():
    ssm = FakeSSM(["missing", "InProgress", "InProgress", "Success"])
    out = cloud.deploy(ssm, "i-123", poll_s=1, sleep=lambda _: None)
    assert out == {"status": "Success", "stdout": "deployed abc", "stderr": ""}
    assert ssm.polls == 4
    assert ssm.sent["DocumentName"] == "AWS-RunShellScript"
    assert ssm.sent["InstanceIds"] == ["i-123"]
    assert ssm.sent["Parameters"]["commands"] == [cloud.DEPLOY_COMMAND]


def test_run_on_server_returns_failures():
    out = cloud.run_on_server(FakeSSM(["Failed"]), "i-123", ["false"], sleep=lambda _: None)
    assert out["status"] == "Failed"


def test_run_on_server_gives_up_after_the_timeout():
    ssm = FakeSSM(["InProgress"] * 200)
    out = cloud.run_on_server(ssm, "i-123", ["sleep 1d"], timeout_s=10, poll_s=5,
                              sleep=lambda _: None)  # fmt: skip
    assert out["status"] == "InProgress"
    assert ssm.polls == 123  # (10 s + 600 s pickup) / 5 s = 122 polls, then one more


# --- CLI wiring


@pytest.mark.parametrize(
    ("argv", "attrs"),
    [
        (["cloud", "secrets", "--region", REGION], {}),
        (["cloud", "seed", "--region", REGION, "--bucket", "b", "--dump", "d"], {"dump": "d"}),
        (["cloud", "release", "--region", REGION, "--bucket", "b"], {"ref": "HEAD"}),
        (["cloud", "deploy", "--region", REGION, "--instance", "i-1"], {"instance": "i-1"}),
        (["cloud", "stop", "--region", REGION, "--instance", "i-1"], {}),
    ],
)
def test_cloud_cli_arguments(argv, attrs):
    args = build_parser().parse_args(argv)
    assert args.cloud_command == argv[1]
    for k, v in attrs.items():
        assert getattr(args, k) == v


def test_cloud_cli_requires_a_region():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["cloud", "secrets"])
