"""Ingestion DAGs, chained by assets (Airflow 3 asset-aware scheduling):

    edgar_poll (hourly) --filings_listed--> filings_download --filings_downloaded-->
    filings_process: stage -> extract_risks -> audit_publish --filings_published-->
    filing_changes (dags/filinglens_changes.py) --changes_published--> dbt_wap

filings_process is Write-Audit-Publish for filings: parsed sections, chunks and extracted risk
factors land in the audit schema, are checked, and only filings that pass reach silver.

Each task runs FilingLens code in its own virtualenv (see docs/DECISIONS.md, D-003). A task
with nothing to do exits with code 99, which Airflow records as "skipped": no asset event,
so the next DAG doesn't run for nothing. Every step is idempotent.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

from lineage_datasets import io

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
NOTHING_TO_DO = 99

filings_listed = Asset(name="filings_listed")
filings_downloaded = Asset(name="filings_downloaded")
filings_published = Asset(name="filings_published")

DEFAULTS = {"retries": 2, "retry_delay": timedelta(minutes=5)}
COMMON = {
    "start_date": datetime(2026, 1, 1),
    "catchup": False,
    "max_active_runs": 1,
    "default_args": DEFAULTS,
    "tags": ["filinglens", "ingest"],
}


@dag(schedule="@hourly", **COMMON)
def edgar_poll():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        skip_on_exit_code=NOTHING_TO_DO,
        **io("edgar_poll.list_new_filings", filings_listed),
    )
    def list_new_filings(run_key: str) -> dict:
        import sys

        from filinglens.db.connection import connect
        from filinglens.edgar.client import EdgarClient
        from filinglens.pipeline import ingest

        with connect(autocommit=True) as conn:
            result = ingest.list_filings(conn, EdgarClient())
            ingest.record_run(conn, "edgar_poll", "list_new_filings", run_key, result)
            pending = ingest.pending_downloads(conn)
        if result.rows_out == 0 and pending == 0:
            sys.exit(99)
        return {"new": result.rows_out}

    list_new_filings(run_key="{{ run_id }}")


@dag(schedule=[filings_listed], **COMMON)
def filings_download():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        skip_on_exit_code=NOTHING_TO_DO,
        **io("filings_download.download", filings_downloaded),
    )
    def download(run_key: str) -> dict:
        import sys

        from filinglens.db.connection import connect
        from filinglens.edgar.client import EdgarClient
        from filinglens.pipeline import ingest

        with connect(autocommit=True) as conn:
            result = ingest.download_filings(conn, EdgarClient())
            ingest.record_run(conn, "filings_download", "download", run_key, result)
            waiting = conn.execute(
                "SELECT count(*) AS n FROM bronze.filing_manifest WHERE status = 'downloaded'"
            ).fetchone()["n"]
        if waiting == 0:
            sys.exit(99)
        return {"downloaded": result.rows_out, "failed": result.rows_rejected}

    download(run_key="{{ run_id }}")


@dag(schedule=[filings_downloaded], **COMMON)
def filings_process():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        skip_on_exit_code=NOTHING_TO_DO,
        execution_timeout=timedelta(hours=2),
        **io("filings_process.stage"),
    )
    def stage(run_key: str) -> dict:
        """Write: parse, chunk and embed downloaded 10-Ks into the audit schema."""
        import sys

        from filinglens.db.connection import connect
        from filinglens.embed.embedder import get_embedder
        from filinglens.pipeline import ingest
        from filinglens.storage.object_store import ObjectStore

        with connect(autocommit=True) as conn:
            result = ingest.stage_filings(conn, ObjectStore(), get_embedder())
            ingest.record_run(conn, "filings_process", "stage", run_key, result)
            waiting = conn.execute(
                "SELECT count(*) AS n FROM bronze.filing_manifest WHERE status = 'staged'"
            ).fetchone()["n"]
        if waiting == 0:
            sys.exit(99)
        return {"staged": result.rows_out, "unreadable": result.rows_rejected}

    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        execution_timeout=timedelta(hours=1),
        **io("filings_process.extract_risks"),
    )
    def extract_risks(run_key: str) -> dict:
        """Write: risk factors from Item 1A (Claude, structured output) into the audit schema."""
        from filinglens.db.connection import connect
        from filinglens.extract.risk_factors import extract_risks as run
        from filinglens.llm.client import LlmClient
        from filinglens.pipeline import ingest

        cfg = ingest.pipeline_config()
        with connect(autocommit=True) as conn:
            result = run(conn, LlmClient(), max_chars=int(cfg["risk_extraction_max_chars"]))
            ingest.record_run(conn, "filings_process", "extract_risks", run_key, result)
        return {"extracted": result.rows_out, "failed": result.rows_rejected,
                "cost_usd": result.detail.get("cost_usd")}  # fmt: skip

    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        skip_on_exit_code=NOTHING_TO_DO,
        **io("filings_process.audit_publish", filings_published),
    )
    def audit_publish(run_key: str) -> dict:
        """Audit + Publish: check staged filings; copy the ones that pass into silver."""
        import sys

        from filinglens.db.connection import connect
        from filinglens.pipeline import ingest
        from filinglens.pipeline.wap import audit_and_publish, run_status

        with connect(autocommit=True) as conn:
            result = audit_and_publish(conn)
            ingest.record_run(conn, "filings_process", "audit_publish", run_key, result,
                              status=run_status(result))  # fmt: skip
        if result.rows_out == 0:
            sys.exit(99)  # nothing new for users: no asset event
        return {"published": result.rows_out, "blocked": result.rows_rejected}

    key = "{{ run_id }}"
    stage(run_key=key) >> extract_risks(run_key=key) >> audit_publish(run_key=key)


edgar_poll()
filings_download()
filings_process()
