"""Write-Audit-Publish for parsed filings (build plan, section 8).

Write:   stage_filings (sections, chunks, embeddings) and extract_risks put a filing's rows in
         the audit schema; the filing's status is 'staged'.
Audit:   audit_filing() checks the staged rows:
         - Items 1A and 7 of a 10-K (pipeline.yaml: required_10k_items), or Part I Item 2
           of a 10-Q (required_10q_items), exist with at least min_section_chars characters;
         - every searchable section has chunks, and every chunk has an embedding;
         - for forms in extract_risk_forms (10-K): risk extraction ran and returned at
           least min_risk_factors risks;
         - every risk factor passes the pydantic schema (filinglens.llm.schemas.RiskFactor),
           and every chunk id it cites exists and belongs to the same filing.
Publish: a filing that passes is copied into the silver tables the copilot reads, replacing
         any earlier copy, in one transaction (readers see the old copy or the new one, never
         a mix). A filing that fails is marked 'failed' with the reasons, its staged rows are
         kept for inspection, and nothing users can see changes. ops.pipeline_runs records the
         run as 'blocked' with the reasons per filing.

The dbt side of the gate (build into `audit`, test, then swap gold) is filinglens.transform.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg
from pydantic import ValidationError

from filinglens.llm.schemas import RiskFactor
from filinglens.pipeline.ingest import (
    StepResult,
    clear_staged,
    embed_items,
    extracts_risks,
    pipeline_config,
    required_items,
)

log = logging.getLogger(__name__)


@dataclass
class StagedFiling:
    accession_no: str
    form: str = "10-K"
    section_chars: dict[str, int] = field(default_factory=dict)  # item -> characters
    chunks_per_item: dict[str, int] = field(default_factory=dict)
    chunks_without_embedding: int = 0
    chunk_ids: set[int] = field(default_factory=set)  # every staged chunk of this filing
    extraction: dict[str, Any] | None = None  # audit.risk_extractions row
    risks: list[dict[str, Any]] = field(default_factory=list)  # audit.risk_factors rows


def audit_filing(f: StagedFiling, cfg: dict[str, Any]) -> list[str]:
    """Every reason the filing cannot be published (empty list: it can)."""
    problems: list[str] = []
    min_chars = int(cfg["min_section_chars"])
    for item in required_items(cfg, f.form):
        n = f.section_chars.get(item)
        if n is None:
            problems.append(f"item {item} missing")
        elif n < min_chars:
            problems.append(f"item {item} has {n} chars (min {min_chars})")
    for item in sorted(embed_items(cfg, f.form) & set(f.section_chars)):
        if f.chunks_per_item.get(item, 0) == 0:
            problems.append(f"item {item} has no chunks")
    if f.chunks_without_embedding:
        problems.append(f"{f.chunks_without_embedding} chunks have no embedding")

    if not extracts_risks(cfg, f.form):
        return problems
    ex = f.extraction
    if ex is None:
        problems.append("risk factors were not extracted")
        return problems
    if ex["status"] != "ok":
        problems.append(f"risk extraction failed: {ex.get('error') or 'unknown error'}")
        return problems
    min_risks = int(cfg.get("min_risk_factors", 1))
    if len(f.risks) < min_risks:
        problems.append(f"{len(f.risks)} risk factors extracted (min {min_risks})")
    for r in f.risks:
        label = f"risk {r['ordinal']}"
        try:
            RiskFactor.model_validate(
                {k: r.get(k) for k in ("title", "category", "summary", "chunk_ids")}
            )
        except ValidationError as e:
            for err in e.errors():
                loc = ".".join(str(x) for x in err["loc"])
                problems.append(f"{label}: {loc}: {err['msg']}")
            continue
        foreign = [c for c in r["chunk_ids"] if c not in f.chunk_ids]
        if foreign:
            problems.append(f"{label} cites chunks not in this filing: {foreign}")
    return problems


def load_staged(conn: psycopg.Connection, accession_no: str) -> StagedFiling:
    row = conn.execute(
        "SELECT form FROM bronze.filing_manifest WHERE accession_no=%s", (accession_no,)
    ).fetchone()
    f = StagedFiling(accession_no, form=row["form"] if row else "10-K")
    for r in conn.execute(
        "SELECT item, char_count FROM audit.filing_sections WHERE accession_no=%s", (accession_no,)
    ):
        f.section_chars[r["item"]] = r["char_count"]
    for r in conn.execute(
        "SELECT chunk_id, item, embedding IS NULL AS no_vec FROM audit.chunks"
        " WHERE accession_no=%s",
        (accession_no,),
    ):
        f.chunk_ids.add(r["chunk_id"])
        f.chunks_per_item[r["item"]] = f.chunks_per_item.get(r["item"], 0) + 1
        f.chunks_without_embedding += int(r["no_vec"])
    f.extraction = conn.execute(
        "SELECT status, error, n_risks FROM audit.risk_extractions WHERE accession_no=%s",
        (accession_no,),
    ).fetchone()
    f.risks = conn.execute(
        "SELECT ordinal, title, category, summary, chunk_ids FROM audit.risk_factors"
        " WHERE accession_no=%s ORDER BY ordinal",
        (accession_no,),
    ).fetchall()
    return f


_PUBLISH_SQL = [
    # comparisons that involve this filing are recomputed from the new rows
    "DELETE FROM silver.filing_changes"
    " WHERE accession_no = %(acc)s OR prior_accession_no = %(acc)s",
    "DELETE FROM silver.risk_factors WHERE accession_no = %(acc)s",
    "DELETE FROM silver.filing_sections WHERE accession_no = %(acc)s",  # chunks cascade
    """
    INSERT INTO silver.filing_sections (section_id, accession_no, cik, form, fiscal_year,
        fiscal_period, item, title, text, char_count, text_hash, method, char_start, anchor,
        source_doc)
    OVERRIDING SYSTEM VALUE
    SELECT section_id, accession_no, cik, form, fiscal_year, fiscal_period, item, title, text,
           char_count, text_hash, method, char_start, anchor, source_doc
    FROM audit.filing_sections WHERE accession_no = %(acc)s
    """,
    """
    INSERT INTO silver.chunks (chunk_id, section_id, ordinal, text, token_count, char_start,
        char_end, embedding, accession_no, cik, fiscal_year, fiscal_period, form, item)
    OVERRIDING SYSTEM VALUE
    SELECT chunk_id, section_id, ordinal, text, token_count, char_start, char_end, embedding,
           accession_no, cik, fiscal_year, fiscal_period, form, item
    FROM audit.chunks WHERE accession_no = %(acc)s
    """,
    """
    INSERT INTO silver.risk_factors (risk_id, accession_no, cik, fiscal_year, ordinal, title,
        category, summary, chunk_ids, prompt_version, model)
    OVERRIDING SYSTEM VALUE
    SELECT risk_id, accession_no, cik, fiscal_year, ordinal,
           regexp_replace(btrim(title), '\\s+', ' ', 'g'), category,
           regexp_replace(btrim(summary), '\\s+', ' ', 'g'), chunk_ids, prompt_version, model
    FROM audit.risk_factors WHERE accession_no = %(acc)s
    """,
    "UPDATE bronze.filing_manifest SET status = 'parsed', error = NULL, updated_at = now()"
    " WHERE accession_no = %(acc)s",
]


def publish_filing(conn: psycopg.Connection, accession_no: str) -> None:
    """Swap the filing's published rows for its staged rows, in one transaction."""
    with conn.transaction():
        for sql in _PUBLISH_SQL:
            conn.execute(sql, {"acc": accession_no})
        clear_staged(conn, accession_no)


def block_filing(conn: psycopg.Connection, accession_no: str, problems: list[str]) -> None:
    conn.execute(
        "UPDATE bronze.filing_manifest SET status = 'failed', error = %s, updated_at = now()"
        " WHERE accession_no = %s",
        (("audit: " + "; ".join(problems))[:2000], accession_no),
    )


_READY_SQL = (
    "SELECT accession_no FROM bronze.filing_manifest WHERE status = 'staged' ORDER BY filed_at"
)
_READY_WITH_RISKS_SQL = """
SELECT m.accession_no FROM bronze.filing_manifest m
LEFT JOIN audit.risk_extractions x ON x.accession_no = m.accession_no
WHERE m.status = 'staged'
  AND (x.accession_no IS NOT NULL OR NOT m.form = ANY(%(extract_forms)s))
ORDER BY m.filed_at
"""


def audit_and_publish(
    conn: psycopg.Connection, cfg: dict[str, Any] | None = None, *, require_risks: bool = True
) -> StepResult:
    """Audit every staged filing whose risk extraction has run, and publish the ones that
    pass. With `require_risks=False` (risk extraction switched off), filings are audited
    without waiting for it and the risk checks are skipped."""
    cfg = cfg or pipeline_config()
    ready_sql = _READY_WITH_RISKS_SQL if require_risks else _READY_SQL
    params = {"extract_forms": cfg.get("extract_risk_forms", ["10-K"])}
    ready = [r["accession_no"] for r in conn.execute(ready_sql, params if require_risks else None)]
    result = StepResult(rows_in=len(ready))
    for acc in ready:
        staged = load_staged(conn, acc)
        if not require_risks:
            staged.extraction = {"status": "ok"}
            cfg = {**cfg, "min_risk_factors": 0}
        problems = audit_filing(staged, cfg)
        if problems:
            block_filing(conn, acc, problems)
            result.rows_rejected += 1
            result.detail.setdefault("blocked", {})[acc] = problems[:20]
            log.warning("blocked %s: %s", acc, "; ".join(problems[:5]))
            continue
        publish_filing(conn, acc)
        result.rows_out += 1
        log.info("published %s", acc)
    result.detail["published"] = result.rows_out
    return result


def run_status(result: StepResult) -> str:
    return "blocked" if result.rows_rejected else "success"
