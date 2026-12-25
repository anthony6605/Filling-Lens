"""Daily XBRL refresh, then dbt:

    xbrl_refresh (daily): load_facts -> dbt_build --financials_published-->

load_facts downloads each company's facts JSON (one bronze copy per day), rebuilds its fiscal
calendar and reloads silver.financial_facts. dbt_build then runs `dbt build`: the concept map
seed, the ref.company snapshot (SCD2), the gold models and their tests. A failing dbt test
fails the task. Phase 3 replaces this with Write-Audit-Publish (build into audit, publish to
gold only when every test passes).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
financials_published = Asset(name="financials_published")


@dag(
    schedule="@daily",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=10)},
    tags=["filinglens", "xbrl", "dbt"],
)
def xbrl_refresh():
    @task.external_python(python=FILINGLENS_PYTHON, expect_airflow=False)
    def load_facts(run_key: str) -> dict:
        from filinglens.db.connection import connect
        from filinglens.edgar.client import EdgarClient
        from filinglens.pipeline.ingest import record_run
        from filinglens.pipeline.xbrl import refresh_xbrl

        with connect(autocommit=True) as conn:
            result = refresh_xbrl(conn, EdgarClient())
            ok = result.rows_out > 0
            record_run(conn, "xbrl_refresh", "load_facts", run_key, result,
                       status="success" if ok else "failed")  # fmt: skip
        if not ok:
            raise RuntimeError(f"no company facts loaded: {result.detail}")
        return {"facts": result.rows_out, "failed_companies": result.rows_rejected}

    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        outlets=[financials_published],
        execution_timeout=timedelta(minutes=30),
    )
    def dbt_build(run_key: str) -> dict:
        import tempfile

        from filinglens.db.connection import connect
        from filinglens.pipeline.ingest import StepResult, record_run
        from filinglens.transform import run_dbt

        with tempfile.TemporaryDirectory(prefix="dbt-") as target:
            ok = run_dbt(["build"], target_path=target)
        with connect(autocommit=True) as conn:
            record_run(conn, "xbrl_refresh", "dbt_build", run_key, StepResult(),
                       status="success" if ok else "failed")  # fmt: skip
        if not ok:
            raise RuntimeError("dbt build failed (see the task log for the failing model/test)")
        return {"dbt": "ok"}

    load_facts(run_key="{{ run_id }}") >> dbt_build(run_key="{{ run_id }}")


xbrl_refresh()
