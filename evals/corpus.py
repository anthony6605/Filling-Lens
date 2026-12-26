"""The retrieval-eval corpus: exactly the data the free evals read, as one fixture file.

CI has no pipeline run behind it, so it loads this file into an empty (migrated) database and
runs `run_evals retrieval --gate`. The file holds, for the filings the text questions search
(each question is filtered to its own filing before ranking, so nothing else matters):
companies, manifest rows, section metadata (titles and anchors, no section text) and chunks
with their stored embeddings as float16; and the gold.fct_financials rows of the companies the
numbers questions ask about. Regenerate after re-embedding or adding eval questions:

    uv run python -m evals.corpus dump       # from the dev database
    uv run python -m evals.corpus load       # into DATABASE_URL (CI)
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import yaml
from psycopg import sql
from psycopg.types.json import Jsonb

from filinglens.copilot.retrieve import _FILINGS_SQL, pick_filings
from filinglens.copilot.scope import load_companies
from filinglens.db.connection import connect

EVALS = Path(__file__).parent
CORPUS = Path(__file__).parents[1] / "tests" / "fixtures" / "evals" / "corpus.json.gz"

SECTION_COLS = ("section_id", "accession_no", "cik", "form", "fiscal_year", "fiscal_period",
                "item", "title", "anchor", "method", "char_start")  # fmt: skip
CHUNK_COLS = ("chunk_id", "section_id", "ordinal", "text", "token_count", "char_start",
              "char_end", "accession_no", "cik", "fiscal_year", "fiscal_period", "form",
              "item")  # fmt: skip


def _cols(cols: tuple[str, ...] | list[str]) -> sql.Composable:
    return sql.SQL(", ").join(map(sql.Identifier, cols))


def _placeholders(cols: tuple[str, ...] | list[str]) -> sql.Composable:
    return sql.SQL(", ").join(sql.Placeholder(c) for c in cols)


_GOLD_DDL = """
CREATE SCHEMA IF NOT EXISTS gold;
CREATE TABLE IF NOT EXISTS gold.fct_financials (
    cik char(10), ticker text, company_name text, fiscal_year integer, fiscal_period text,
    period_start date, period_end date, revenue numeric, cost_of_revenue numeric,
    gross_profit numeric, gross_profit_is_derived boolean, operating_income numeric,
    net_income numeric, gross_margin numeric, operating_margin numeric, net_margin numeric,
    revenue_growth_yoy numeric, net_income_growth_yoy numeric, gross_margin_change_pp numeric,
    operating_margin_change_pp numeric, net_margin_change_pp numeric, lineage jsonb
);
"""


def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, date | datetime):
        return v.isoformat()
    return v


def eval_accessions(conn: psycopg.Connection) -> list[str]:
    questions = yaml.safe_load((EVALS / "questions.yaml").read_text())["questions"]
    companies = load_companies(conn)
    accs: list[str] = []
    for q in questions:
        if q["type"] not in ("text", "both") or "items" not in q:
            continue
        filings = conn.execute(_FILINGS_SQL, (list(companies[q["ticker"]].ciks),)).fetchall()
        tenq = q.get("form") == "10-Q"
        accs += pick_filings(
            filings, ("10-Q",) if tenq else (), (q["fiscal_year"],),
            (q["fiscal_period"],) if tenq else (),
        )  # fmt: skip
    return sorted(set(accs))


def dump(path: Path = CORPUS) -> dict[str, int]:
    questions = yaml.safe_load((EVALS / "questions.yaml").read_text())["questions"]
    with connect() as conn:
        accs = eval_accessions(conn)
        tickers = sorted({q["ticker"] for q in questions if q.get("ticker")})
        out: dict[str, Any] = {
            "companies": conn.execute(
                "SELECT cik, ticker, name, fiscal_year_end, role FROM silver.companies"
                " WHERE ticker = ANY(%s) ORDER BY cik", (tickers,),
            ).fetchall(),
            "manifest": conn.execute(
                "SELECT accession_no, cik, form, filed_at, report_date, primary_doc"
                " FROM bronze.filing_manifest WHERE accession_no = ANY(%s) ORDER BY 1", (accs,),
            ).fetchall(),
            "sections": conn.execute(
                sql.SQL("SELECT {} FROM silver.filing_sections WHERE accession_no = ANY(%s)"
                        " ORDER BY section_id").format(_cols(SECTION_COLS)), (accs,),
            ).fetchall(),
            "financials": conn.execute(
                "SELECT * FROM gold.fct_financials WHERE ticker = ANY(%s)"
                " ORDER BY ticker, fiscal_year, fiscal_period", (tickers,),
            ).fetchall(),
        }  # fmt: skip
        chunks = []
        for r in conn.execute(
            sql.SQL(
                "SELECT {}, embedding::text AS emb FROM silver.chunks"
                " WHERE accession_no = ANY(%s) ORDER BY chunk_id"
            ).format(_cols(CHUNK_COLS)),
            (accs,),
        ):
            vec = np.array(json.loads(r.pop("emb")), dtype=np.float16)
            chunks.append({**r, "emb": base64.b64encode(vec.tobytes()).decode()})
        out["chunks"] = chunks
    for k in ("companies", "manifest", "sections", "financials"):
        out[k] = [{c: _plain(v) for c, v in row.items()} for row in out[k]]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(out, separators=(",", ":")).encode(), 9, mtime=0))
    return {k: len(v) for k, v in out.items()}


def load(url: str | None = None, path: Path = CORPUS) -> dict[str, int]:
    data = json.loads(gzip.decompress(path.read_bytes()))
    with connect(url, autocommit=False) as conn, conn.transaction():
        conn.execute(_GOLD_DDL)
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end, role)"
                " VALUES (%(cik)s, %(ticker)s, %(name)s, %(fiscal_year_end)s, %(role)s)"
                " ON CONFLICT DO NOTHING",
                data["companies"],
            )
            cur.executemany(
                "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at,"
                " report_date, primary_doc, status) VALUES (%(accession_no)s, %(cik)s, %(form)s,"
                " %(filed_at)s, %(report_date)s, %(primary_doc)s, 'parsed')",
                data["manifest"],
            )
            cur.executemany(
                sql.SQL(
                    "INSERT INTO silver.filing_sections ({}, text, char_count, text_hash)"
                    " OVERRIDING SYSTEM VALUE VALUES ({}, '', 0, repeat('0', 64))"
                ).format(_cols(SECTION_COLS), _placeholders(SECTION_COLS)),
                data["sections"],
            )
            rows = []
            for c in data["chunks"]:
                vec = np.frombuffer(base64.b64decode(c["emb"]), dtype=np.float16)
                emb = "[" + ",".join(f"{x:.5f}" for x in vec.astype(np.float32)) + "]"
                rows.append({**c, "emb": emb})
            cur.executemany(
                sql.SQL(
                    "INSERT INTO silver.chunks ({}, embedding) OVERRIDING SYSTEM VALUE"
                    " VALUES ({}, %(emb)s::vector)"
                ).format(_cols(CHUNK_COLS), _placeholders(CHUNK_COLS)),
                rows,
            )
            fin = [
                {**r, "lineage": Jsonb(r["lineage"]) if r.get("lineage") is not None else None}
                for r in data["financials"]
            ]
            if fin:
                cols = list(fin[0])
                cur.executemany(
                    sql.SQL("INSERT INTO gold.fct_financials ({}) VALUES ({})").format(
                        _cols(cols), _placeholders(cols)
                    ),
                    fin,
                )
    return {k: len(v) for k, v in data.items()}


def main() -> None:
    p = argparse.ArgumentParser(prog="evals.corpus")
    p.add_argument("action", choices=["dump", "load"])
    args = p.parse_args()
    counts = dump() if args.action == "dump" else load()
    print(f"{args.action}: {counts} ({CORPUS})")


if __name__ == "__main__":
    main()
