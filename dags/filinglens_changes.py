"""What changed, after new filings are published:

    filing_changes (on filings_published): detect -> explain --changes_published--> dbt_wap

detect compares each published 10-K with the company's previous one (code only: paragraph
diff, risk-factor matching, number moves). explain asks Claude to explain only those
differences; a report is published only if it passes the guard.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

from lineage_datasets import io

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
filings_published = Asset(name="filings_published")
changes_published = Asset(name="changes_published")


@dag(
    schedule=[filings_published],
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=10)},
    tags=["filinglens", "changes"],
)
def filing_changes():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        execution_timeout=timedelta(hours=1),
        **io("filing_changes.detect"),
    )
    def detect(run_key: str) -> dict:
        from filinglens.changes.detector import detect_changes
        from filinglens.db.connection import connect
        from filinglens.embed.embedder import get_embedder
        from filinglens.pipeline.ingest import record_run

        with connect(autocommit=True) as conn:
            result = detect_changes(conn, get_embedder())
            record_run(conn, "filing_changes", "detect", run_key, result)
        return {"compared": result.rows_out}

    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        execution_timeout=timedelta(hours=1),
        **io("filing_changes.explain", changes_published),
    )
    def explain(run_key: str) -> dict:
        from filinglens.changes.detector import changes_config
        from filinglens.changes.explain import explain_changes
        from filinglens.db.connection import connect
        from filinglens.llm.client import LlmClient
        from filinglens.pipeline.ingest import record_run

        with connect(autocommit=True) as conn:
            result = explain_changes(conn, LlmClient(), changes_config())
            record_run(conn, "filing_changes", "explain", run_key, result,
                       status="blocked" if result.rows_rejected else "success")  # fmt: skip
        return {"reports": result.rows_out, "blocked": result.rows_rejected,
                "cost_usd": result.detail.get("cost_usd")}  # fmt: skip

    key = "{{ run_id }}"
    detect(run_key=key) >> explain(run_key=key)


filing_changes()
