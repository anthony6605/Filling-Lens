"""What each FilingLens task reads and writes, for OpenLineage (D-054).

The tasks run FilingLens code in a separate interpreter (@task.external_python), so no
OpenLineage extractor can see their SQL. Each task instead declares its datasets here, and
`io("<dag>.<task>")` turns them into the task's inlets and outlets. Airflow ignores
OpenLineage Dataset objects for scheduling, so the Assets that chain the DAGs are unchanged.

Names follow the OpenLineage naming spec: Postgres tables are namespace postgres://<host>:<port>
and name <database>.<schema>.<table>; objects are s3://<bucket> and <prefix>. The SEC APIs are
named by their URL. tests/unit/test_lineage_datasets.py checks every table against the
migrations and the dbt project, and that every task declares its datasets.

Not a DAG file: .airflowignore keeps the DAG processor from parsing it.
"""

from __future__ import annotations

import os
from typing import Any

PG_NAMESPACE = "postgres://postgres:5432"  # the compose service name, as the tasks connect
DATABASE = "filinglens"

Ref = tuple[str, str]  # (namespace, name)


def table(qualified: str) -> Ref:
    return (PG_NAMESPACE, f"{DATABASE}.{qualified}")


def objects(prefix: str) -> Ref:
    return (f"s3://{os.environ.get('S3_BUCKET', 'filinglens')}", prefix)


SEC_SUBMISSIONS = ("https://data.sec.gov", "submissions")
SEC_COMPANY_FACTS = ("https://data.sec.gov", "api/xbrl/companyfacts")
SEC_ARCHIVES = ("https://www.sec.gov", "Archives/edgar/data")

# dbt_wap reads the dbt project's sources and publishes its tables, views, seeds and snapshot
# (transform/; the test compares these lists with the project).
DBT_SOURCES = [
    "bronze.filing_manifest",
    "ref.fiscal_calendar",
    "silver.change_reports",
    "silver.companies",
    "silver.filing_changes",
    "silver.financial_facts",
    "silver.number_moves",
    "silver.risk_changes",
    "silver.risk_factors",
    "silver.section_changes",
]
DBT_RELATIONS = [
    "gold.fct_financials",
    "gold.fct_financials_annual",
    "gold.fct_risk_profile",
    "gold.mart_company_snapshot",
    "gold.mart_filing_changes",
    "gold.metricflow_time_spine",
    "ref.company",
    "ref.company_snapshot",
    "ref.concept_map",
]

# "<dag_id>.<task_id>": (inputs, outputs)
TASKS: dict[str, tuple[list[Ref], list[Ref]]] = {
    "edgar_poll.list_new_filings": (
        [SEC_SUBMISSIONS],
        [table("silver.companies"), table("bronze.filing_manifest"), objects("cache/sec")],
    ),
    "filings_download.download": (
        [table("bronze.filing_manifest"), SEC_ARCHIVES],
        [table("bronze.filing_manifest"), objects("bronze/filings"), objects("cache/sec")],
    ),
    "filings_process.stage": (
        [
            table("bronze.filing_manifest"),
            objects("bronze/filings"),
            table("silver.companies"),
            table("ref.fiscal_calendar"),
        ],
        [table("audit.filing_sections"), table("audit.chunks"), table("bronze.filing_manifest")],
    ),
    "filings_process.extract_risks": (
        [
            table("audit.filing_sections"),
            table("audit.chunks"),
            table("bronze.filing_manifest"),
            table("silver.companies"),
        ],
        [table("audit.risk_extractions"), table("audit.risk_factors")],
    ),
    "filings_process.audit_publish": (
        [
            table("audit.filing_sections"),
            table("audit.chunks"),
            table("audit.risk_extractions"),
            table("audit.risk_factors"),
            table("bronze.filing_manifest"),
        ],
        [
            table("silver.filing_sections"),
            table("silver.chunks"),
            table("silver.risk_factors"),
            table("bronze.filing_manifest"),
        ],
    ),
    "xbrl_refresh.load_facts": (
        [SEC_COMPANY_FACTS, table("silver.companies")],
        [objects("bronze/xbrl"), table("silver.financial_facts"), table("ref.fiscal_calendar")],
    ),
    "filing_changes.detect": (
        [
            table("silver.filing_sections"),
            table("silver.risk_factors"),
            table("silver.companies"),
            table("bronze.filing_manifest"),
            table("gold.fct_financials"),
        ],
        [
            table("silver.filing_changes"),
            table("silver.section_changes"),
            table("silver.risk_changes"),
            table("silver.number_moves"),
        ],
    ),
    "filing_changes.explain": (
        [
            table("silver.filing_changes"),
            table("silver.section_changes"),
            table("silver.risk_changes"),
            table("silver.number_moves"),
            table("silver.risk_factors"),
            table("silver.filing_sections"),
            table("bronze.filing_manifest"),
        ],
        [table("audit.change_reports"), table("silver.change_reports")],
    ),
    "dbt_wap.build_audit_publish": (
        [table(t) for t in DBT_SOURCES],
        [table(t) for t in DBT_RELATIONS],
    ),
    "alerts.send": (
        [
            table("bronze.filing_manifest"),
            table("silver.companies"),
            table("gold.mart_filing_changes"),
        ],
        [table("ops.alerts")],
    ),
}

# Tasks that move no data between datasets (they still send job events).
NO_DATASETS = {"evals_nightly.run", "filinglens_healthcheck.check"}


def _dataset(ref: Ref) -> Any:
    from openlineage.client.event_v2 import Dataset  # in Airflow's environment only

    return Dataset(namespace=ref[0], name=ref[1])


def io(key: str, *assets: Any) -> dict[str, list[Any]]:
    """inlets/outlets for a task: its declared datasets, plus the Assets it updates."""
    inputs, outputs = TASKS[key]
    return {
        "inlets": [_dataset(r) for r in inputs],
        "outlets": [*assets, *(_dataset(r) for r in outputs)],
    }
