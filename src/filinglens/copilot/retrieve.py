"""Filtered vector search over silver.chunks.

Filters (company CIKs, fiscal years, optional items) are applied BEFORE similarity ranking:
10-Ks of different years read almost the same, so similarity alone mixes them up. Each
company in scope gets its own top-k, so one company can't crowd out another.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from filinglens.copilot.scope import Company, Scope
from filinglens.embed.embedder import Embedder

_SEARCH_SQL = """
SELECT k.chunk_id, k.text, k.item, k.fiscal_year, k.form, k.accession_no, k.cik,
       s.title AS section_title, s.anchor, m.primary_doc,
       1 - (k.embedding <=> %(q)s::vector) AS score
FROM silver.chunks k
JOIN silver.filing_sections s USING (section_id)
JOIN bronze.filing_manifest m ON m.accession_no = k.accession_no
WHERE k.cik = ANY(%(ciks)s)
  AND k.fiscal_year = ANY(%(years)s)
  AND (%(items)s::text[] IS NULL OR k.item = ANY(%(items)s::text[]))
ORDER BY k.embedding <=> %(q)s::vector
LIMIT %(k)s
"""
_LATEST_FY_SQL = """
SELECT max(fiscal_year) AS fy FROM silver.chunks WHERE cik = ANY(%s) AND form = '10-K'
"""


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


def latest_fiscal_year(conn: psycopg.Connection, company: Company) -> int | None:
    row = conn.execute(_LATEST_FY_SQL, (list(company.ciks),)).fetchone()
    return row["fy"] if row else None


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
        for company in scope.companies:
            years = list(scope.fiscal_years)
            if not years:
                latest = latest_fiscal_year(conn, company)
                years = [latest] if latest else []
            if not years:
                continue
            params = {"q": q, "ciks": list(company.ciks), "years": years, "k": candidates}
            rows = conn.execute(_SEARCH_SQL, {**params, "items": list(scope.items) or None})
            rows = rows.fetchall()
            if scope.items and len(rows) < k_per_company:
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
