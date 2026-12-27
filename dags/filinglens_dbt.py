"""dbt Write-Audit-Publish (build plan, section 8):

    dbt_wap (on changes_published OR facts_loaded) --gold_published-->

Builds every dbt model and seed into the `audit` schema, runs all tests there (including the
20% row-count shrink limit), and only if everything passes moves the tested relations into
gold and ref in one transaction. A failed test leaves gold untouched: the task fails (no
retries: re-running on the same data fails the same way) and ops.pipeline_runs records the
failing nodes.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import Asset, dag, task

from lineage_datasets import io

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
changes_published = Asset(name="changes_published")
facts_loaded = Asset(name="facts_loaded")
gold_published = Asset(name="gold_published")


@dag(
    schedule=(changes_published | facts_loaded),
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 0},
    tags=["filinglens", "dbt", "wap"],
)
def dbt_wap():
    @task.external_python(
        python=FILINGLENS_PYTHON,
        expect_airflow=False,
        execution_timeout=timedelta(minutes=30),
        **io("dbt_wap.build_audit_publish", gold_published),
    )
    def build_audit_publish(run_key: str) -> dict:
        import tempfile

        from filinglens.db.connection import connect
        from filinglens.pipeline.ingest import StepResult, record_run
        from filinglens.transform import dbt_wap as run

        with tempfile.TemporaryDirectory(prefix="dbt-") as target:
            result = run(target_path=target)
        step = StepResult(
            rows_out=len(result.published),
            rows_rejected=len(result.failures),
            detail={"stage": result.stage, "published": result.published,
                    "failures": result.failures[:50]},
        )  # fmt: skip
        with connect(autocommit=True) as conn:
            record_run(conn, "dbt_wap", "build_audit_publish", run_key, step,
                       status="success" if result.ok else "blocked")  # fmt: skip
        if not result.ok:
            raise RuntimeError(f"blocked at {result.stage}; gold unchanged: {result.failures[:5]}")
        return {"published": result.published}

    build_audit_publish(run_key="{{ run_id }}")


dbt_wap()
