"""Run dbt and MetricFlow against the FilingLens database.

The dbt profile (transform/profiles.yml) reads its connection from environment variables; this
module derives them from DATABASE_URL so there is one source of truth. The password goes in a
DBT_ENV_SECRET_ variable, which dbt scrubs from its logs.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

from filinglens.config import get_settings


def dbt_env(database_url: str) -> dict[str, str]:
    info = conninfo_to_dict(database_url)
    return {
        "FILINGLENS_DB_HOST": str(info.get("host", "localhost")),
        "FILINGLENS_DB_PORT": str(info.get("port", "5432")),
        "FILINGLENS_DB_USER": str(info.get("user", "")),
        "DBT_ENV_SECRET_FILINGLENS_DB_PASSWORD": str(info.get("password", "")),
        "FILINGLENS_DB_NAME": str(info.get("dbname", "")),
        "DO_NOT_TRACK": "1",
    }


def transform_dir() -> Path:
    return get_settings().transform_dir


@contextmanager
def _environ(extra: dict[str, str]) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in extra}
    os.environ.update(extra)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_dbt(
    args: Sequence[str], database_url: str | None = None, *, target_path: str | None = None
) -> bool:
    """Run a dbt command in-process (dbtRunner). Returns True on success. `target_path`
    moves dbt's artifacts and logs (default: transform/target and transform/logs)."""
    from dbt.cli.main import dbtRunner

    settings = get_settings()
    project = str(settings.transform_dir)
    env = dbt_env(database_url or settings.database_url)
    extra = ["--target-path", target_path, "--log-path", target_path] if target_path else []
    with _environ(env):
        res = dbtRunner().invoke(
            [*args, "--project-dir", project, "--profiles-dir", project, *extra]
        )
    if res.exception is not None:
        raise res.exception
    return bool(res.success)


def run_mf(args: Sequence[str], database_url: str | None = None) -> subprocess.CompletedProcess:
    """Run a MetricFlow CLI command (`mf ...`) from the dbt project directory."""
    settings = get_settings()
    project = settings.transform_dir
    env = {**os.environ, **dbt_env(database_url or settings.database_url)}
    env["DBT_PROFILES_DIR"] = str(project)
    mf = Path(sys.executable).with_name("mf")
    return subprocess.run(  # noqa: S603 - our own mf binary; args come from the local CLI
        [str(mf), *args], cwd=project, env=env, capture_output=True, text=True, check=False
    )
