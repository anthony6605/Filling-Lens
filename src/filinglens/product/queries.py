"""Read queries behind the API and the dashboard. Fixed, parameterized SQL over published data
only: gold (dbt, after Write-Audit-Publish), the silver tables the copilot reads, and the
manifest and ops.alerts for live filing dates and alerts. No LLM here."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg

from filinglens.copilot.numbers import filing_index_url

RISK_CATEGORIES = (
    "macro", "competition", "regulatory", "legal", "supply_chain",
    "cyber", "financial", "operational", "esg", "other",
)  # fmt: skip


def _num(v: Any) -> float | None:
    return None if v is None else float(v)


def _pct(v: Any) -> float | None:
    """Gold stores margins and growth as ratios; the API returns percent."""
    return None if v is None else round(float(Decimal(v) * 100), 4)


def doc_url(cik: str, accession_no: str, primary_doc: str | None, anchor: str | None = None):
    url = filing_index_url(cik, accession_no)
    if primary_doc:
        url += primary_doc
        if anchor:
            url += f"#{anchor}"
    return url


# ----------------------------------------------------------------------------- companies
_COMPANY_SQL = """
SELECT ticker, name, cik, fiscal_year_end FROM silver.companies
WHERE ticker = %s AND role = 'current'
"""


def company(conn: psycopg.Connection, ticker: str) -> dict[str, Any] | None:
    row = conn.execute(_COMPANY_SQL, (ticker.upper(),)).fetchone()
    return dict(row) if row else None


_COMPANIES_SQL = """
WITH last_filed AS (
    SELECT c.ticker,
           max(m.filed_at) FILTER (WHERE m.form IN ('10-K', '10-K/A')) AS last_10k,
           max(m.filed_at) FILTER (WHERE m.form IN ('10-Q', '10-Q/A')) AS last_10q,
           max(m.filed_at) FILTER (WHERE m.form IN ('8-K', '8-K/A')) AS last_8k
    FROM bronze.filing_manifest m JOIN silver.companies c USING (cik)
    GROUP BY c.ticker
),
recent_alerts AS (
    SELECT ticker, count(*) AS n, max(filed_at) AS last_alert
    FROM ops.alerts WHERE filed_at >= current_date - 30 AND status = 'sent'
    GROUP BY ticker
)
SELECT s.*, f.last_10k, f.last_10q, f.last_8k,
       coalesce(a.n, 0) AS alerts_30d, a.last_alert
FROM gold.mart_company_snapshot s
LEFT JOIN last_filed f USING (ticker)
LEFT JOIN recent_alerts a USING (ticker)
ORDER BY s.ticker
"""


def list_companies(conn: psycopg.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute(_COMPANIES_SQL).fetchall():
        out.append(
            {
                "ticker": r["ticker"],
                "name": r["company_name"],
                "cik": r["cik"],
                "fiscal_year_end": r["fiscal_year_end"],
                "latest": {
                    "fiscal_year": r["financials_fiscal_year"],
                    "period_end": r["financials_period_end"],
                    "revenue": _num(r["revenue"]),
                    "net_income": _num(r["net_income"]),
                    "gross_margin_pct": _pct(r["gross_margin"]),
                    "operating_margin_pct": _pct(r["operating_margin"]),
                    "net_margin_pct": _pct(r["net_margin"]),
                    "revenue_growth_yoy_pct": _pct(r["revenue_growth_yoy"]),
                },
                "risks": {
                    "fiscal_year": r["risk_fiscal_year"],
                    "risk_count": r["risk_count"],
                    "new_risk_count": r["new_risk_count"],
                    "removed_risk_count": r["removed_risk_count"],
                },
                "latest_10k": {
                    "accession_no": r["latest_10k_accession_no"],
                    "fiscal_year": r["latest_10k_fiscal_year"],
                    "filed_at": r["latest_10k_filed_at"],
                    "has_report": r["latest_10k_has_report"],
                },
                "last_filed": {"10-K": r["last_10k"], "10-Q": r["last_10q"], "8-K": r["last_8k"]},
                "alerts_30d": r["alerts_30d"],
                "last_alert": r["last_alert"],
            }
        )
    return out


# ----------------------------------------------------------------------------- financials
_FIN_SQL = """
SELECT fiscal_year, fiscal_period, period_start, period_end, revenue, gross_profit,
       gross_profit_is_derived, operating_income, net_income, gross_margin, operating_margin,
       net_margin, revenue_growth_yoy, net_income_growth_yoy, gross_margin_change_pp,
       operating_margin_change_pp, net_margin_change_pp, lineage
FROM gold.fct_financials
WHERE ticker = %(ticker)s
  AND (CASE WHEN %(annual)s THEN fiscal_period = 'FY' ELSE fiscal_period <> 'FY' END)
ORDER BY fiscal_year, fiscal_period
"""


def financials(
    conn: psycopg.Connection, cik: str, ticker: str, *, annual: bool = True
) -> list[dict[str, Any]]:
    rows = conn.execute(_FIN_SQL, {"ticker": ticker.upper(), "annual": annual}).fetchall()
    out = []
    for r in rows:
        lineage = r["lineage"] or {}
        sources = {
            k: {
                "concept": v.get("concept"),
                "accession_no": v.get("accession_no"),
                "sec_url": filing_index_url(cik, v["accession_no"])
                if v.get("accession_no")
                else None,
            }
            for k, v in lineage.items()
        }
        out.append(
            {
                "fiscal_year": r["fiscal_year"],
                "fiscal_period": r["fiscal_period"],
                "period_start": r["period_start"],
                "period_end": r["period_end"],
                "revenue": _num(r["revenue"]),
                "gross_profit": _num(r["gross_profit"]),
                "gross_profit_is_derived": r["gross_profit_is_derived"],
                "operating_income": _num(r["operating_income"]),
                "net_income": _num(r["net_income"]),
                "gross_margin_pct": _pct(r["gross_margin"]),
                "operating_margin_pct": _pct(r["operating_margin"]),
                "net_margin_pct": _pct(r["net_margin"]),
                "revenue_growth_yoy_pct": _pct(r["revenue_growth_yoy"]),
                "net_income_growth_yoy_pct": _pct(r["net_income_growth_yoy"]),
                "gross_margin_change_pp": _num(r["gross_margin_change_pp"]),
                "operating_margin_change_pp": _num(r["operating_margin_change_pp"]),
                "net_margin_change_pp": _num(r["net_margin_change_pp"]),
                "sources": sources,
            }
        )
    return out


# ----------------------------------------------------------------------------- risks
_RISK_YEARS_SQL = """
SELECT DISTINCT r.fiscal_year, r.accession_no, m.primary_doc, m.filed_at
FROM silver.risk_factors r
JOIN silver.companies c ON c.cik = r.cik
JOIN bronze.filing_manifest m ON m.accession_no = r.accession_no
WHERE c.ticker = %s AND r.fiscal_year IS NOT NULL
ORDER BY r.fiscal_year DESC, m.filed_at DESC
"""

_RISKS_SQL = """
SELECT r.risk_id, r.title, r.category, r.summary, r.chunk_ids, r.ordinal,
       rc.change_type, rc.similarity, p.title AS prior_title
FROM silver.risk_factors r
LEFT JOIN silver.risk_changes rc
       ON rc.accession_no = r.accession_no AND rc.risk_id = r.risk_id
LEFT JOIN silver.risk_factors p ON p.risk_id = rc.prior_risk_id
WHERE r.accession_no = %s
ORDER BY r.ordinal NULLS LAST, r.risk_id
"""

_REMOVED_SQL = """
SELECT p.risk_id, p.title, p.category, p.summary, p.fiscal_year
FROM silver.risk_changes rc JOIN silver.risk_factors p ON p.risk_id = rc.prior_risk_id
WHERE rc.accession_no = %s AND rc.change_type = 'removed'
ORDER BY p.ordinal NULLS LAST, p.risk_id
"""

_EVIDENCE_SQL = """
SELECT k.chunk_id, k.item, s.anchor, s.title AS section_title,
       coalesce(s.source_doc, m.primary_doc) AS primary_doc, m.cik,
       k.accession_no
FROM silver.chunks k
JOIN silver.filing_sections s USING (section_id)
JOIN bronze.filing_manifest m ON m.accession_no = k.accession_no
WHERE k.chunk_id = ANY(%s)
"""


def _evidence(conn: psycopg.Connection, chunk_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not chunk_ids:
        return {}
    return {
        r["chunk_id"]: {
            "chunk_id": r["chunk_id"],
            "item": r["item"],
            "section_title": r["section_title"],
            "sec_url": doc_url(r["cik"], r["accession_no"], r["primary_doc"], r["anchor"]),
        }
        for r in conn.execute(_EVIDENCE_SQL, (chunk_ids,)).fetchall()
    }


def risks(
    conn: psycopg.Connection, cik: str, ticker: str, fiscal_year: int | None = None
) -> dict[str, Any] | None:
    """Risk factors of one published 10-K (default: the latest), with their change status
    versus the previous 10-K. None when the company has no published risk factors."""
    years = conn.execute(_RISK_YEARS_SQL, (ticker.upper(),)).fetchall()
    if not years:
        return None
    available = sorted({y["fiscal_year"] for y in years}, reverse=True)
    pick = next((y for y in years if fiscal_year in (None, y["fiscal_year"])), None)
    if pick is None:
        return {"fiscal_year": fiscal_year, "available_fiscal_years": available, "risks": None}
    acc = pick["accession_no"]
    rows = conn.execute(_RISKS_SQL, (acc,)).fetchall()
    ev = _evidence(conn, sorted({c for r in rows for c in (r["chunk_ids"] or [])}))
    counts = {c: 0 for c in RISK_CATEGORIES}
    items = []
    for r in rows:
        counts[r["category"]] = counts.get(r["category"], 0) + 1
        items.append(
            {
                "risk_id": r["risk_id"],
                "title": r["title"],
                "category": r["category"],
                "summary": r["summary"],
                "change": r["change_type"],  # None for the oldest loaded 10-K
                "prior_title": r["prior_title"] if r["change_type"] == "rewritten" else None,
                "evidence": [ev[c] for c in (r["chunk_ids"] or []) if c in ev],
            }
        )
    removed = [dict(r) for r in conn.execute(_REMOVED_SQL, (acc,)).fetchall()]
    return {
        "ticker": ticker.upper(),
        "fiscal_year": pick["fiscal_year"],
        "accession_no": acc,
        "filed_at": pick["filed_at"],
        "sec_url": doc_url(cik, acc, pick["primary_doc"]),
        "available_fiscal_years": available,
        "risk_count": len(items),
        "by_category": counts,
        "risks": items,
        "removed_since_prior": removed,
    }


# ----------------------------------------------------------------------------- changes
_CHANGES_LIST_SQL = """
SELECT accession_no, ticker, company_name, fiscal_year, prior_fiscal_year, form, filed_at,
       sections_changed, new_risk_count, removed_risk_count, rewritten_risk_count,
       number_move_count, has_report
FROM gold.mart_filing_changes
WHERE (%(ticker)s::text IS NULL OR ticker = %(ticker)s)
ORDER BY filed_at DESC, ticker
LIMIT %(limit)s
"""


def recent_changes(
    conn: psycopg.Connection, ticker: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    params = {"ticker": ticker.upper() if ticker else None, "limit": limit}
    return [dict(r) for r in conn.execute(_CHANGES_LIST_SQL, params).fetchall()]


_CHANGE_SQL = "SELECT * FROM gold.mart_filing_changes WHERE accession_no = %s"

_RISK_CHANGES_SQL = """
SELECT rc.change_type, rc.similarity,
       r.risk_id, r.title, r.category, r.summary,
       p.risk_id AS prior_risk_id, p.title AS prior_title, p.category AS prior_category,
       p.summary AS prior_summary
FROM silver.risk_changes rc
LEFT JOIN silver.risk_factors r ON r.risk_id = rc.risk_id
LEFT JOIN silver.risk_factors p ON p.risk_id = rc.prior_risk_id
WHERE rc.accession_no = %s AND rc.change_type IN ('new', 'removed', 'rewritten')
ORDER BY rc.change_type, coalesce(r.ordinal, p.ordinal), coalesce(r.risk_id, p.risk_id)
"""

_DOCS_SQL = """
SELECT accession_no, cik, primary_doc FROM bronze.filing_manifest WHERE accession_no = ANY(%s)
"""


def filing_changes(conn: psycopg.Connection, accession_no: str) -> dict[str, Any] | None:
    row = conn.execute(_CHANGE_SQL, (accession_no,)).fetchone()
    if not row:
        return None
    r = dict(row)
    docs = {
        d["accession_no"]: doc_url(d["cik"], d["accession_no"], d["primary_doc"])
        for d in conn.execute(_DOCS_SQL, ([r["accession_no"], r["prior_accession_no"]],)).fetchall()
    }
    risk_changes: dict[str, list[dict[str, Any]]] = {"new": [], "removed": [], "rewritten": []}
    for c in conn.execute(_RISK_CHANGES_SQL, (accession_no,)).fetchall():
        entry = {
            "risk_id": c["risk_id"],
            "title": c["title"],
            "category": c["category"],
            "summary": c["summary"],
        }
        if c["change_type"] == "removed":
            entry = {
                "risk_id": c["prior_risk_id"],
                "title": c["prior_title"],
                "category": c["prior_category"],
                "summary": c["prior_summary"],
            }
        elif c["change_type"] == "rewritten":
            entry.update(
                prior_risk_id=c["prior_risk_id"],
                prior_title=c["prior_title"],
                similarity=_num(c["similarity"]),
            )
        risk_changes[c["change_type"]].append(entry)
    return {
        "accession_no": r["accession_no"],
        "ticker": r["ticker"],
        "company_name": r["company_name"],
        "form": r["form"],
        "fiscal_year": r["fiscal_year"],
        "filed_at": r["filed_at"],
        "sec_url": docs.get(r["accession_no"]),
        "prior_accession_no": r["prior_accession_no"],
        "prior_fiscal_year": r["prior_fiscal_year"],
        "prior_sec_url": docs.get(r["prior_accession_no"]),
        "sections": {
            "changed": r["sections_changed"],
            "paragraphs_added": r["paragraphs_added"],
            "paragraphs_removed": r["paragraphs_removed"],
            "paragraphs_rewritten": r["paragraphs_rewritten"],
            "paragraphs_unchanged": r["paragraphs_unchanged"],
            "by_item": r["section_stats"] or {},
        },
        "risk_counts": {
            "new": r["new_risk_count"],
            "removed": r["removed_risk_count"],
            "rewritten": r["rewritten_risk_count"],
            "unchanged": r["unchanged_risk_count"],
        },
        "risk_changes": risk_changes,
        "number_moves": r["number_moves"] or [],
        "report": r["report"] if r["has_report"] else None,
        "report_citations": (r["report_citations"] or {}) if r["has_report"] else {},
        "report_published_at": r["report_published_at"],
        "detector_version": r["detector_version"],
    }


# ----------------------------------------------------------------------------- alerts
_ALERTS_SQL = """
SELECT alert_id, accession_no, ticker, kind, form, items, filed_at, subject, channel, status,
       created_at, sent_at, cik
FROM ops.alerts
WHERE (%(ticker)s::text IS NULL OR ticker = %(ticker)s)
ORDER BY created_at DESC, alert_id DESC
LIMIT %(limit)s
"""


def list_alerts(
    conn: psycopg.Connection, ticker: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    out = []
    params = {"ticker": ticker.upper() if ticker else None, "limit": limit}
    for r in conn.execute(_ALERTS_SQL, params).fetchall():
        a = dict(r)
        a["sec_url"] = filing_index_url(a.pop("cik"), a["accession_no"])
        a["items"] = list(a["items"] or [])
        out.append(a)
    return out


# ----------------------------------------------------------------------------- feedback
def save_feedback(
    conn: psycopg.Connection, answer_id: UUID, rating: int, comment: str | None
) -> int | None:
    """Store a thumbs up/down for an answer. None when the answer id is unknown."""
    if not conn.execute("SELECT 1 FROM ops.answers WHERE answer_id = %s", (answer_id,)).fetchone():
        return None
    row = conn.execute(
        "INSERT INTO ops.feedback (answer_id, rating, comment) VALUES (%s, %s, %s)"
        " RETURNING feedback_id",
        (answer_id, rating, comment or None),
    ).fetchone()
    return row["feedback_id"]
