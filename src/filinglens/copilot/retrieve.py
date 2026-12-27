"""Filtered vector search over silver.chunks.

Filters are applied BEFORE similarity ranking: 10-Ks of different years (and a 10-K and the
10-Qs of the same year) read almost the same, so similarity alone mixes them up. Each company
in scope is first narrowed to specific filings: its 10-K for the fiscal years asked about (the
latest 10-K when none is named), and/or the 10-Qs that match. Then optional items, then
similarity. Each company gets its own top-k, so one company can't crowd out another.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from filinglens.copilot.scope import Scope
from filinglens.embed.embedder import Embedder

_SEARCH_SQL = """
SELECT k.chunk_id, k.text, k.item, k.fiscal_year, k.fiscal_period, k.form, k.accession_no, k.cik,
       s.title AS section_title, s.anchor,
       coalesce(s.source_doc, m.primary_doc) AS primary_doc,
       1 - (k.embedding <=> %(q)s::vector) AS score
FROM silver.chunks k
JOIN silver.filing_sections s USING (section_id)
JOIN bronze.filing_manifest m ON m.accession_no = k.accession_no
WHERE k.cik = ANY(%(ciks)s)
  AND k.accession_no = ANY(%(accs)s)
  AND (%(items)s::text[] IS NULL OR k.item = ANY(%(items)s::text[]))
ORDER BY k.embedding <=> %(q)s::vector
LIMIT %(k)s
"""
# The published filings of a company, newest first.
_FILINGS_SQL = """
SELECT DISTINCT s.accession_no, s.form, s.fiscal_year, s.fiscal_period, m.report_date
FROM silver.filing_sections s
JOIN bronze.filing_manifest m ON m.accession_no = s.accession_no
WHERE s.cik = ANY(%s)
ORDER BY m.report_date DESC
"""
# 10-K item -> the 10-Q item that covers the same ground.
TEN_Q_ITEM = {"7": "I-2", "7A": "I-3", "9A": "I-4", "8": "I-1", "3": "II-1", "1A": "II-1A"}


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    ticker: str
    company: str
    cik: str
    form: str
    fiscal_year: int
    item: str
    section_title: str
    accession_no: str
    primary_doc: str
    anchor: str | None
    text: str
    score: float
    fiscal_period: str = "FY"

    @property
    def period(self) -> str:
        """FY2026, or FY2027 Q1 for a 10-Q."""
        fp = "" if self.fiscal_period in ("FY", "", None) else f" {self.fiscal_period}"
        return f"FY{self.fiscal_year}{fp}"

    @property
    def ref(self) -> str:
        return f"c:{self.chunk_id}"

    @property
    def sec_url(self) -> str:
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/"
            f"{self.accession_no.replace('-', '')}/{self.primary_doc}"
        )
        return f"{url}#{self.anchor}" if self.anchor else url


def _vec(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def pick_filings(
    filings: list[dict],
    forms: tuple[str, ...] | list[str],
    years: tuple[int, ...] | list[int],
    quarters: tuple[str, ...] | list[str],
) -> list[str]:
    """Accession numbers to search, from a company's published filings (newest first).

    10-K: the ones for the years named, else the latest. 10-Q: the quarters and years named;
    a quarter without a year -> its latest one; years without a quarter -> every 10-Q of those
    years; neither -> the latest 10-Q."""
    out: list[str] = []
    tenks = [f for f in filings if f["form"] == "10-K"]
    tenqs = [f for f in filings if f["form"] == "10-Q"]
    if "10-K" in (forms or ("10-K",)):
        chosen = [f for f in tenks if f["fiscal_year"] in years] if years else tenks[:1]
        out += [f["accession_no"] for f in chosen]
    if "10-Q" in forms:
        if quarters:
            for q in quarters:
                match = [f for f in tenqs if f["fiscal_period"] == q]
                if years:
                    out += [f["accession_no"] for f in match if f["fiscal_year"] in years]
                elif match:
                    out.append(match[0]["accession_no"])
        elif years:
            out += [f["accession_no"] for f in tenqs if f["fiscal_year"] in years]
        elif tenqs:
            out.append(tenqs[0]["accession_no"])
    return list(dict.fromkeys(out))


def search_items(
    items: tuple[str, ...] | list[str], forms: tuple[str, ...] | list[str]
) -> list[str]:
    """The router names 10-K items; add the matching 10-Q items when 10-Qs are searched."""
    out = list(items)
    if "10-Q" in forms:
        out += [TEN_Q_ITEM[i] for i in items if i in TEN_Q_ITEM]
    return list(dict.fromkeys(out))


def search(
    conn: psycopg.Connection,
    embedder: Embedder,
    question: str,
    scope: Scope,
    *,
    k_per_company: int = 6,
    candidates: int = 20,
) -> list[RetrievedChunk]:
    q = _vec(embedder.embed_query(question))
    results: list[RetrievedChunk] = []
    with conn.transaction():
        # pgvector: keep scanning the HNSW index until enough rows pass the filters
        conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        items = search_items(scope.items, scope.forms)
        for company in scope.companies:
            filings = conn.execute(_FILINGS_SQL, (list(company.ciks),)).fetchall()
            accs = pick_filings(filings, scope.forms, scope.fiscal_years, scope.quarters)
            if not accs:
                continue
            params = {"q": q, "ciks": list(company.ciks), "accs": accs, "k": candidates}
            rows = conn.execute(_SEARCH_SQL, {**params, "items": items or None})
            rows = rows.fetchall()
            if items and len(rows) < k_per_company:
                # the item filter is a hint from the router: top up from all items
                seen = {r["chunk_id"] for r in rows}
                more = conn.execute(_SEARCH_SQL, {**params, "items": None}).fetchall()
                rows += [r for r in more if r["chunk_id"] not in seen]
            for r in rows[:k_per_company]:
                results.append(
                    RetrievedChunk(
                        chunk_id=r["chunk_id"],
                        ticker=company.ticker,
                        company=company.name,
                        cik=r["cik"],
                        form=r["form"],
                        fiscal_year=r["fiscal_year"],
                        fiscal_period=r["fiscal_period"] or "FY",
                        item=r["item"],
                        section_title=r["section_title"] or "",
                        accession_no=r["accession_no"],
                        primary_doc=r["primary_doc"],
                        anchor=r["anchor"],
                        text=r["text"],
                        score=float(r["score"]),
                    )
                )
    return results
