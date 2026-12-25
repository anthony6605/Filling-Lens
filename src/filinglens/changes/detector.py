"""Find what changed between each published 10-K and the company's previous one.

For every pair that has no comparison yet (or one made by an older detector_version):
- sections: paragraph diff of each item in `compare_items` (section_diff);
- risk factors: this year's matched to last year's, then new/removed confirmed against the
  other year's Item 1A text (risk_matching);
- numbers: big year-over-year moves from gold.fct_financials (number_moves).
Results go to silver.filing_changes, section_changes, risk_changes and number_moves, one pair
per transaction. No LLM is involved; explain.py writes the report from these rows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from filinglens.changes.number_moves import fetch_moves
from filinglens.changes.risk_matching import RiskRef, confirm_with_text, match_risks
from filinglens.changes.section_diff import diff_paragraphs, split_paragraphs, stats
from filinglens.config import load_yaml
from filinglens.copilot.scope import load_companies
from filinglens.embed.embedder import Embedder
from filinglens.pipeline.ingest import StepResult

log = logging.getLogger(__name__)


def changes_config() -> dict[str, Any]:
    return load_yaml("changes.yaml")


@dataclass(frozen=True)
class FilingPair:
    ticker: str
    cik: str
    accession_no: str
    fiscal_year: int
    prior_accession_no: str
    prior_fiscal_year: int


# Published 10-Ks per ticker (a predecessor CIK's filings count for its successor's ticker).
_PAIRS_SQL = """
WITH filings AS (
    SELECT DISTINCT s.accession_no, s.cik, s.fiscal_year, c.ticker, m.filed_at
    FROM silver.filing_sections s
    JOIN silver.companies c ON c.cik = s.cik
    JOIN bronze.filing_manifest m ON m.accession_no = s.accession_no
    WHERE s.form = '10-K' AND s.fiscal_year IS NOT NULL
), ordered AS (
    SELECT f.*,
           lag(accession_no) OVER w AS prior_accession_no,
           lag(fiscal_year) OVER w AS prior_fiscal_year
    FROM filings f
    WINDOW w AS (PARTITION BY ticker ORDER BY fiscal_year, filed_at)
)
SELECT o.ticker, o.cik, o.accession_no, o.fiscal_year, o.prior_accession_no,
       o.prior_fiscal_year
FROM ordered o
LEFT JOIN silver.filing_changes fc ON fc.accession_no = o.accession_no
WHERE o.prior_accession_no IS NOT NULL
  AND (fc.accession_no IS NULL OR fc.detector_version <> %(version)s
       OR fc.prior_accession_no <> o.prior_accession_no)
ORDER BY o.ticker, o.fiscal_year
"""


def pending_pairs(conn: psycopg.Connection, version: str) -> list[FilingPair]:
    return [FilingPair(**r) for r in conn.execute(_PAIRS_SQL, {"version": version})]


def _sections(conn: psycopg.Connection, accession_no: str) -> dict[str, str]:
    return {
        r["item"]: r["text"]
        for r in conn.execute(
            "SELECT item, text FROM silver.filing_sections WHERE accession_no = %s", (accession_no,)
        )
    }


def _risks(conn: psycopg.Connection, accession_no: str) -> list[RiskRef]:
    return [
        RiskRef(r["risk_id"], r["title"], r["summary"], r["category"])
        for r in conn.execute(
            "SELECT risk_id, title, summary, category FROM silver.risk_factors"
            " WHERE accession_no = %s ORDER BY ordinal NULLS LAST, risk_id",
            (accession_no,),
        )
    ]


def detect_pair(
    conn: psycopg.Connection, embedder: Embedder, pair: FilingPair, cfg: dict[str, Any]
) -> dict[str, Any]:
    """Compare one pair and store the result (replacing any earlier comparison)."""
    new_secs, old_secs = (
        _sections(conn, pair.accession_no),
        _sections(conn, pair.prior_accession_no),
    )
    min_chars = int(cfg["min_paragraph_chars"])
    section_stats: dict[str, dict[str, int]] = {}
    section_rows = []
    for item in cfg["compare_items"]:
        if item not in new_secs or item not in old_secs:
            continue
        changes = diff_paragraphs(
            split_paragraphs(old_secs[item], min_chars),
            split_paragraphs(new_secs[item], min_chars),
            same=float(cfg["paragraph_same"]),
            rewritten=float(cfg["paragraph_rewritten"]),
        )
        section_stats[item] = stats(changes)
        section_rows += [(item, c) for c in changes if c.change_type != "same"]

    current, prior = _risks(conn, pair.accession_no), _risks(conn, pair.prior_accession_no)
    matches = match_risks(
        current,
        prior,
        embedder.embed_passages,
        threshold=float(cfg["risk_match"]),
        title_same=float(cfg["risk_title_same"]),
    )
    matches = confirm_with_text(
        matches, current, prior, new_secs.get("1A", ""), old_secs.get("1A", "")
    )
    companies = load_companies(conn)
    moves = (
        fetch_moves(
            conn, companies[pair.ticker], pair.fiscal_year,
            margin_pp=float(cfg["margin_move_pp"]), growth_pp=float(cfg["growth_move_pp"]),
        )
        if pair.ticker in companies else []
    )  # fmt: skip

    with conn.transaction():
        conn.execute(
            "DELETE FROM silver.filing_changes WHERE accession_no = %s", (pair.accession_no,)
        )
        conn.execute(
            "INSERT INTO silver.filing_changes (accession_no, prior_accession_no, cik, ticker,"
            " fiscal_year, prior_fiscal_year, section_stats, detector_version)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                pair.accession_no, pair.prior_accession_no, pair.cik, pair.ticker,
                pair.fiscal_year, pair.prior_fiscal_year, Jsonb(section_stats),
                str(cfg["detector_version"]),
            ),
        )  # fmt: skip
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO silver.section_changes (accession_no, item, change_type, old_index,"
                " new_index, old_text, new_text, similarity)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (pair.accession_no, item, c.change_type, c.old_index, c.new_index,
                     c.old_text, c.new_text, c.similarity)
                    for item, c in section_rows
                ],
            )  # fmt: skip
            cur.executemany(
                "INSERT INTO silver.risk_changes (accession_no, change_type, risk_id,"
                " prior_risk_id, similarity) VALUES (%s, %s, %s, %s, %s)",
                [
                    (pair.accession_no, m.change_type, m.risk_id, m.prior_risk_id, m.similarity)
                    for m in matches
                ],
            )
            cur.executemany(
                "INSERT INTO silver.number_moves (accession_no, metric, label, fiscal_year,"
                " value, prior_value, change, threshold, fact_refs)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (pair.accession_no, m.metric, m.label, m.fiscal_year, m.value,
                     m.prior_value, m.change, m.threshold, m.fact_refs)
                    for m in moves
                ],
            )  # fmt: skip
    counts: dict[str, int] = {}
    for m in matches:
        counts[m.change_type] = counts.get(m.change_type, 0) + 1
    return {"sections": section_stats, "risks": counts, "number_moves": len(moves)}


def detect_changes(
    conn: psycopg.Connection, embedder: Embedder, cfg: dict[str, Any] | None = None
) -> StepResult:
    cfg = cfg or changes_config()
    pairs = pending_pairs(conn, str(cfg["detector_version"]))
    result = StepResult(rows_in=len(pairs))
    for pair in pairs:
        summary = detect_pair(conn, embedder, pair, cfg)
        result.rows_out += 1
        result.detail[f"{pair.ticker} FY{pair.fiscal_year}"] = summary["risks"]
        log.info(
            "%s FY%d vs FY%d: risks %s, %d number moves", pair.ticker, pair.fiscal_year,
            pair.prior_fiscal_year, summary["risks"], summary["number_moves"],
        )  # fmt: skip
    return result
