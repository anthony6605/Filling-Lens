"""Phase 6: run FilingLens on one AWS server (infra/, D-053).

Commands run from the owner's machine with the owner's AWS credentials (boto3's default chain:
`aws configure`, AWS_PROFILE, ...). None of them prints a secret.

- push_secrets: copies the secrets in `.env` (Claude key, SEC User-Agent, SMTP) to SSM
  Parameter Store as SecureStrings under /filinglens/. The server reads them when it deploys,
  so they never appear in Terraform state or in the release archive.
- mirror_bucket / seed: copies the local object store (downloaded filings, the SEC cache)
  to the server's S3 bucket with each object's metadata ("fetched-at" decides whether the SEC
  cache is fresh), plus a pg_dump of the local database. The server restores the dump if its
  database is empty, so nothing already downloaded or paid for is fetched again.
- release / deploy: a `git archive` of a commit goes to s3://<bucket>/releases/ (the repo is
  private, so the server can't clone it); deploy runs the server's deploy script through SSM
  Run Command and waits for it.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from filinglens.config import REPO_ROOT, Settings

PARAMETER_PREFIX = "/filinglens"
RELEASES = "releases"
CURRENT_RELEASE_KEY = f"{RELEASES}/current"
SEED_DUMP_KEY = "seed/filinglens.dump"
MIRROR_PREFIXES = ("bronze/", "cache/")
DEPLOY_COMMAND = "/usr/local/bin/filinglens-deploy"

# Settings copied to SSM: (parameter name, environment variable on the server).
_SECRET_SETTINGS = [
    ("anthropic_api_key", "ANTHROPIC_API_KEY"),
    ("sec_user_agent_name", "SEC_USER_AGENT_NAME"),
    ("sec_user_agent_email", "SEC_USER_AGENT_EMAIL"),
    ("llm_monthly_budget_usd", "LLM_MONTHLY_BUDGET_USD"),
    ("smtp_host", "SMTP_HOST"),
    ("smtp_port", "SMTP_PORT"),
    ("smtp_user", "SMTP_USER"),
    ("smtp_password", "SMTP_PASSWORD"),
    ("alert_email_from", "ALERT_EMAIL_FROM"),
    ("alert_email_to", "ALERT_EMAIL_TO"),
]
REQUIRED_SECRETS = ("anthropic_api_key", "sec_user_agent_name", "sec_user_agent_email")


def _value(settings: Settings, name: str) -> str:
    v = getattr(settings, name)
    if v is None:
        return ""
    if hasattr(v, "get_secret_value"):
        v = v.get_secret_value()
    return str(v).strip()


def push_secrets(ssm: BaseClient, settings: Settings, prefix: str = PARAMETER_PREFIX) -> list[str]:
    """Write the non-empty secret settings to SSM as SecureStrings, named after the server's
    environment variable (/filinglens/ANTHROPIC_API_KEY). Returns the names written."""
    missing = [n for n in REQUIRED_SECRETS if not _value(settings, n)]
    if missing:
        raise ValueError(f"set {', '.join(m.upper() for m in missing)} in .env first")
    # The server writes each value single-quoted into its .env (infra/server/deploy.sh).
    bad = [
        env for name, env in _SECRET_SETTINGS if any(c in _value(settings, name) for c in "'\t\n")
    ]
    if bad:
        raise ValueError(f"{', '.join(bad)} must not contain a single quote, tab or newline")
    written = []
    for name, env in _SECRET_SETTINGS:
        value = _value(settings, name)
        if not value:
            continue
        ssm.put_parameter(Name=f"{prefix}/{env}", Value=value, Type="SecureString", Overwrite=True)
        written.append(f"{prefix}/{env}")
    return written


@dataclass
class MirrorResult:
    copied: int = 0
    skipped: int = 0
    bytes_copied: int = 0


def _objects(client: BaseClient, bucket: str, prefix: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            out[o["Key"]] = o["Size"]
    return out


def mirror_bucket(
    src: BaseClient,
    src_bucket: str,
    dst: BaseClient,
    dst_bucket: str,
    prefixes: tuple[str, ...] = MIRROR_PREFIXES,
    progress: Callable[[str], None] | None = None,
) -> MirrorResult:
    """Copy objects under `prefixes` that the destination lacks (or holds with another size),
    keeping content type and user metadata. Re-running copies nothing new."""
    result = MirrorResult()
    for prefix in prefixes:
        have = _objects(dst, dst_bucket, prefix)
        for key, size in sorted(_objects(src, src_bucket, prefix).items()):
            if have.get(key) == size:
                result.skipped += 1
                continue
            obj = src.get_object(Bucket=src_bucket, Key=key)
            dst.put_object(
                Bucket=dst_bucket,
                Key=key,
                Body=obj["Body"].read(),
                ContentType=obj.get("ContentType") or "application/octet-stream",
                Metadata=obj.get("Metadata") or {},
            )
            result.copied += 1
            result.bytes_copied += size
            if progress and result.copied % 100 == 0:
                progress(f"{result.copied} objects copied")
    return result


def upload_seed_dump(dst: BaseClient, bucket: str, dump: Path) -> int:
    """Upload a pg_dump (custom format) for the server to restore into an empty database."""
    dst.upload_file(str(dump), bucket, SEED_DUMP_KEY)
    return dump.stat().st_size


def git_archive(ref: str = "HEAD", repo: Path = REPO_ROOT) -> tuple[str, bytes]:
    """(commit sha, tar.gz of the commit's files). Only committed files: no .env, no data."""
    git = shutil.which("git") or "git"
    sha = subprocess.run(  # noqa: S603 - git with a ref from the owner's own command line
        [git, "rev-parse", "--short=12", ref], cwd=repo, check=True, capture_output=True,
        text=True,
    ).stdout.strip()  # fmt: skip
    data = subprocess.run(  # noqa: S603 - same
        [git, "archive", "--format=tar.gz", sha], cwd=repo, check=True, capture_output=True
    ).stdout
    return sha, data


def upload_release(dst: BaseClient, bucket: str, sha: str, archive: bytes) -> str:
    """Store releases/<sha>.tar.gz and point releases/current at it. Returns the key."""
    key = f"{RELEASES}/{sha}.tar.gz"
    dst.put_object(Bucket=bucket, Key=key, Body=archive, ContentType="application/gzip")
    dst.put_object(Bucket=bucket, Key=CURRENT_RELEASE_KEY, Body=sha.encode(),
                   ContentType="text/plain")  # fmt: skip
    return key


def current_release(dst: BaseClient, bucket: str) -> str | None:
    try:
        return dst.get_object(Bucket=bucket, Key=CURRENT_RELEASE_KEY)["Body"].read().decode()
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise


_DONE = {"Success", "Cancelled", "TimedOut", "Failed", "Cancelling"}


def run_on_server(
    ssm: BaseClient,
    instance_id: str,
    commands: list[str],
    *,
    timeout_s: int = 3600,
    poll_s: float = 15.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run shell commands on the server with SSM Run Command and wait for them. Returns
    {status, stdout, stderr} (SSM keeps the last 24,000 characters of each)."""
    cmd = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": commands, "executionTimeout": [str(timeout_s)]},
        TimeoutSeconds=600,  # time allowed for the instance to pick the command up
        Comment="filinglens",
    )["Command"]["CommandId"]
    waited = 0.0
    while True:
        sleep(poll_s)
        waited += poll_s
        try:
            inv = ssm.get_command_invocation(CommandId=cmd, InstanceId=instance_id)
        except ClientError as e:  # the invocation can take a moment to appear
            if e.response.get("Error", {}).get("Code") != "InvocationDoesNotExist":
                raise
            continue
        if inv["Status"] in _DONE or waited > timeout_s + 600:
            return {
                "status": inv["Status"],
                "stdout": inv.get("StandardOutputContent", ""),
                "stderr": inv.get("StandardErrorContent", ""),
            }


def deploy(ssm: BaseClient, instance_id: str, **kw: Any) -> dict[str, Any]:
    return run_on_server(ssm, instance_id, [DEPLOY_COMMAND], **kw)
