"""Daily XBRL refresh:

    xbrl_refresh (daily): load_facts --facts_loaded--> dbt_wap (dags/filinglens_dbt.py)

load_facts downloads each company's facts JSON (one bronze copy per day), rebuilds its fiscal
calendar and reloads silver.financial_facts. dbt_wap then builds and tests the gold models in
the audit schema and publishes them only if every test passes.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

from lineage_datasets import io

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
facts_loaded = Asset(name="facts_loaded")


@dag(
    schedule="@daily",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=10)},
    tags=["filinglens", "xbrl"],
)
def xbrl_refresh():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        **io("xbrl_refresh.load_facts", facts_loaded),
    )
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

    load_facts(run_key="{{ run_id }}")


xbrl_refresh()
