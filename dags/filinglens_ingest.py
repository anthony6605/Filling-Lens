"""Ingestion DAGs, chained by assets (Airflow 3 asset-aware scheduling):

    edgar_poll (hourly) --filings_listed--> filings_download --filings_downloaded-->
    filings_process --filings_published--> (dbt_wap in phase 3)

Each task runs FilingLens code in its own virtualenv (see docs/DECISIONS.md, D-003). A task
with nothing to do exits with code 99, which Airflow records as "skipped": no asset event,
so the next DAG doesn't run for nothing. Every step is idempotent.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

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
        outlets=[filings_listed],
    )
    def list_new_filings(run_key: str) -> dict:
        import sys

        from filinglens.db.connection import connect
        from filinglens.edgar.client import EdgarClient
        from filinglens.pipeline import ingest

        with connect(autocommit=True) as conn:
            result = ingest.list_filings(conn, EdgarClient())
            ingest.record_run(conn, "edgar_poll", "list_new_filings", run_key, result)
            pending = conn.execute(
                "SELECT count(*) AS n FROM bronze.filing_manifest m"
                " WHERE m.status = 'listed' AND m.form = '10-K'"
            ).fetchone()["n"]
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
        outlets=[filings_downloaded],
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
        outlets=[filings_published],
        execution_timeout=timedelta(hours=2),
    )
    def parse_chunk_embed(run_key: str) -> dict:
        import sys

        from filinglens.db.connection import connect
        from filinglens.embed.embedder import get_embedder
        from filinglens.pipeline import ingest
        from filinglens.storage.object_store import ObjectStore

        with connect(autocommit=True) as conn:
            result = ingest.process_filings(conn, ObjectStore(), get_embedder())
            ingest.record_run(conn, "filings_process", "parse_chunk_embed", run_key, result)
        if result.rows_out == 0:
            sys.exit(99)
        return {"parsed": result.rows_out, "rejected": result.rows_rejected}

    parse_chunk_embed(run_key="{{ run_id }}")


edgar_poll()
filings_download()
filings_process()
