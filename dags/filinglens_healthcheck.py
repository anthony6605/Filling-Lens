"""Smoke-test DAG: proves Airflow can run FilingLens code in its isolated virtualenv
and reach Postgres and object storage. Trigger it by hand; it has no schedule."""

from __future__ import annotations

import os

from airflow.sdk import dag, task

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")


@dag(schedule=None, catchup=False, tags=["filinglens", "ops"])
def filinglens_healthcheck():
    @task.external_python(python=FILINGLENS_PYTHON, expect_airflow=False)
    def check() -> dict:
        # Runs inside the FilingLens venv, so imports must happen here.
        import filinglens
        from filinglens.db.connection import connect
        from filinglens.storage.object_store import ensure_bucket

        with connect() as conn:
            n = conn.execute("SELECT count(*) AS n FROM ops.schema_migrations").fetchone()["n"]
        ensure_bucket()
        return {"version": filinglens.__version__, "migrations": n}

    check()


filinglens_healthcheck()
