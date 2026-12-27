"""Email alerts every 30 minutes (config/alerts.yaml):

- an 8-K from a watchlist company with a watched item (default 1.01, 2.01, 2.02, 5.02);
- a new 10-K/10-Q from a watchlist company, with its what-changed report when there is one.

Reads bronze.filing_manifest (filled hourly by filinglens_ingest) and the published
gold.mart_filing_changes. No LLM calls. Each filing gets at most one alert (ops.alerts).
With SMTP_HOST empty the emails are printed to this task's log.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import dag, task

from lineage_datasets import io

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")


@dag(
    schedule=timedelta(minutes=30),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=5)},
    tags=["filinglens", "alerts"],
)
def alerts():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        execution_timeout=timedelta(minutes=10),
        **io("alerts.send"),
    )
    def send(run_key: str) -> dict:
        from filinglens.alerts.run import run_alerts
        from filinglens.alerts.sender import get_sender
        from filinglens.db.connection import connect
        from filinglens.pipeline.ingest import record_run

        with connect(autocommit=True) as conn:
            result = run_alerts(conn, get_sender())
            record_run(conn, "alerts", "send", run_key, result,
                       status="failed" if result.rows_rejected else "success")  # fmt: skip
        if result.rows_rejected:
            # Recorded in ops.alerts for a retry next run; fail the task so it is visible.
            raise RuntimeError(f"{result.rows_rejected} alert(s) failed to send")
        return {"sent": result.rows_out, "waiting": len(result.detail["waiting_for_report"])}

    send(run_key="{{ run_id }}")


alerts()
