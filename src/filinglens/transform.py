"""Run dbt and MetricFlow against the FilingLens database, and the dbt side of
Write-Audit-Publish.

The dbt profile (transform/profiles.yml) reads its connection from environment variables; this
module derives them from DATABASE_URL so there is one source of truth. The password goes in a
DBT_ENV_SECRET_ variable, which dbt scrubs from its logs.

dbt_wap():
1. `dbt snapshot` updates ref.company_snapshot (SCD2 history is append-only and stays in ref);
2. Write + Audit: `dbt build --target audit` builds every seed and model into the `audit`
   schema and runs every test there, including max_shrink (no table may lose more than 20% of
   its rows versus the published copy);
3. Publish: only if everything passed, each tested relation is moved into its published
   schema (gold or ref), replacing the old one, in a single transaction. Readers see the old
   tables until the commit and the new ones after it. If anything failed, gold and ref are
   untouched and the failing nodes are reported.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from filinglens.config import get_settings
from filinglens.db.connection import connect

log = logging.getLogger(__name__)
AUDIT_SCHEMA = "audit"
DEFAULT_SCHEMA = "gold"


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


# ----------------------------------------------------------------------------- write-audit-publish
@dataclass
class WapResult:
    ok: bool
    stage: str  # snapshot | audit | publish | done
    published: list[str] = field(default_factory=list)  # schema.name moved into place
    failures: list[str] = field(default_factory=list)  # failing dbt nodes, with messages


def _load_artifact(target_path: str, name: str) -> dict[str, Any]:
    path = Path(target_path) / name
    return json.loads(path.read_text()) if path.exists() else {}


def failed_nodes(run_results: dict[str, Any]) -> list[str]:
    out = []
    for r in run_results.get("results", []):
        if r.get("status") in ("fail", "error", "runtime error"):
            msg = " ".join(str(r.get("message") or "").split())[:200]
            out.append(f"{r['unique_id']}: {r['status']} {msg}".strip())
    return out


def publishable(manifest: dict[str, Any], run_results: dict[str, Any]) -> list[tuple[str, str]]:
    """(name, published schema) of every model and seed built successfully in `audit`."""
    built = {r["unique_id"] for r in run_results.get("results", []) if r.get("status") == "success"}
    out = []
    for uid, node in manifest.get("nodes", {}).items():
        if node.get("resource_type") not in ("model", "seed") or uid not in built:
            continue
        if node.get("config", {}).get("materialized") == "ephemeral":
            continue
        if node.get("schema") != AUDIT_SCHEMA:
            continue
        schema = node.get("config", {}).get("schema") or DEFAULT_SCHEMA
        out.append((node.get("alias") or node["name"], schema))
    return sorted(out)


_RELKIND_SQL = """
SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relname = %s
"""
_KIND = {"r": "TABLE", "p": "TABLE", "v": "VIEW", "m": "MATERIALIZED VIEW"}


def publish_relations(conn: psycopg.Connection, relations: Sequence[tuple[str, str]]) -> list[str]:
    """Move audit.<name> to <schema>.<name>, replacing the published relation, all in one
    transaction (no CASCADE: an unexpected dependent object makes the publish fail safely)."""
    done = []
    with conn.transaction():
        for name, schema in relations:
            new = conn.execute(_RELKIND_SQL, (AUDIT_SCHEMA, name)).fetchone()
            if new is None:
                raise RuntimeError(f"{AUDIT_SCHEMA}.{name} was not built")
            old = conn.execute(_RELKIND_SQL, (schema, name)).fetchone()
            if old is not None:
                conn.execute(
                    sql.SQL("DROP {} {}.{}").format(
                        sql.SQL(_KIND[_relkind(old)]), sql.Identifier(schema), sql.Identifier(name)
                    )
                )
            conn.execute(
                sql.SQL("ALTER {} {}.{} SET SCHEMA {}").format(
                    sql.SQL(_KIND[_relkind(new)]), sql.Identifier(AUDIT_SCHEMA),
                    sql.Identifier(name), sql.Identifier(schema),
                )
            )  # fmt: skip
            done.append(f"{schema}.{name}")
    return done


def _relkind(row: Any) -> str:
    return row["relkind"] if isinstance(row, dict) else row[0]


def dbt_wap(database_url: str | None = None, *, target_path: str) -> WapResult:
    """Snapshot, build and test in `audit`, then publish to gold/ref only if all passed."""
    url = database_url or get_settings().database_url
    if not run_dbt(["snapshot"], url, target_path=target_path):
        return WapResult(
            False,
            "snapshot",
            failures=failed_nodes(_load_artifact(target_path, "run_results.json")),
        )
    ok = run_dbt(
        ["build", "--target", "audit", "--exclude", "resource_type:snapshot"],
        url, target_path=target_path,
    )  # fmt: skip
    run_results = _load_artifact(target_path, "run_results.json")
    if not ok:
        failures = failed_nodes(run_results) or ["dbt build failed (see the dbt log)"]
        log.warning("dbt audit build failed; gold not changed: %s", failures)
        return WapResult(False, "audit", failures=failures)
    relations = publishable(_load_artifact(target_path, "manifest.json"), run_results)
    if not relations:
        return WapResult(False, "publish", failures=["nothing was built in the audit schema"])
    with connect(url, autocommit=True) as conn:
        published = publish_relations(conn, relations)
    log.info("published %d relations: %s", len(published), ", ".join(published))
    return WapResult(True, "done", published=published)
