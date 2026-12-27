"""Nightly evals (build plan sections 7 and 11), PAUSED until the owner turns it on.

Runs the free retrieval and changes evals, then the full e2e eval through Claude when its
estimated cost is under EVALS_NIGHTLY_MAX_USD (default $2, the owner's ask-first limit). Every
call also goes through the LLM client's monthly budget check. Unchanged questions over
unchanged data come from the LLM cache, so a night with no new filings or prompts costs
about $0. Writes evals/reports/<date>.md (mounted from the repo). Fails if retrieval recall
drops more than 5 points below evals/baseline.json.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from airflow.sdk import dag, task

FILINGLENS_PYTHON = os.environ.get("FILINGLENS_PYTHON", "/opt/filinglens/venv/bin/python")
PROJECT = os.environ.get("FILINGLENS_PROJECT", "/opt/filinglens/project")


@dag(
    schedule="30 6 * * *",  # 06:30 UTC, after the overnight filing and XBRL runs
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=True,
    default_args={"retries": 0},
    tags=["filinglens", "evals"],
)
def evals_nightly():
    @task.external_python(
        python=FILINGLENS_PYTHON, expect_airflow=False, execution_timeout=timedelta(hours=1)
    )
    def run(project: str, max_usd: str) -> dict:
        import sys

        sys.path.insert(0, project)
        from evals.run_evals import run_nightly

        path, code = run_nightly(float(max_usd))
        print(path.read_text())
        if code:
            raise RuntimeError("retrieval recall dropped more than 5 points below the baseline")
        return {"report": str(path)}

    run(project=PROJECT, max_usd=os.environ.get("EVALS_NIGHTLY_MAX_USD", "2"))


evals_nightly()
