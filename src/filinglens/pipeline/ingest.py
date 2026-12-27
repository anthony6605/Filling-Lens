"""Ingestion steps run by the Airflow DAGs (and the CLI). Every step is idempotent.

sync_companies -> list_filings -> download_filings -> stage_filings
(silver.companies)  (bronze.filing_manifest)  (bronze objects)  (audit sections, chunks)

Staged filings then go through risk extraction (filinglens.extract.risk_factors) and
Write-Audit-Publish (filinglens.pipeline.wap), which copies them into silver only when every
check passes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from filinglens.config import load_predecessor_ciks, load_tickers, load_yaml
from filinglens.edgar.client import EdgarClient
from filinglens.edgar.exhibits import fetch_annual_report_docs
from filinglens.edgar.submissions import (
    Filing,
    Submissions,
    fiscal_quarter_for,
    fiscal_year_for,
    resolve_ciks,
)
from filinglens.embed.embedder import Embedder
from filinglens.parse.chunking import chunk_text, clean_text, repeated_noise_lines
from filinglens.parse.html_to_text import find_item_anchors, find_item_anchors_10q, html_to_text
from filinglens.parse.references import Document
from filinglens.parse.sections import item_label, split_filing
from filinglens.storage.object_store import ObjectStore

log = logging.getLogger(__name__)


def pipeline_config() -> dict[str, Any]:
    return load_yaml("pipeline.yaml")


def is_quarterly(form: str) -> bool:
    return form.startswith("10-Q")


def required_items(cfg: dict[str, Any], form: str) -> list[str]:
    return list(cfg["required_10q_items" if is_quarterly(form) else "required_10k_items"])


def embed_items(cfg: dict[str, Any], form: str) -> set[str]:
    return set(cfg["embed_items_10q" if is_quarterly(form) else "embed_items"])


def extracts_risks(cfg: dict[str, Any], form: str) -> bool:
    return form in cfg.get("extract_risk_forms", ["10-K"])


@dataclass
class StepResult:
    rows_in: int = 0
    rows_out: int = 0
    rows_rejected: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


def record_run(
    conn: psycopg.Connection,
    dag_id: str,
    task_id: str,
    run_key: str | None,
    result: StepResult,
    status: str = "success",
) -> None:
    conn.execute(
        "INSERT INTO ops.pipeline_runs (dag_id, task_id, run_key, finished_at, rows_in, rows_out,"
        " rows_rejected, status, detail) VALUES (%s, %s, %s, now(), %s, %s, %s, %s, %s)",
        (
            dag_id,
            task_id,
            run_key,
            result.rows_in,
            result.rows_out,
            result.rows_rejected,
            status,
            Jsonb(result.detail),
        ),
    )


# ----------------------------------------------------------------------------- companies
_UPSERT_COMPANY = """
INSERT INTO silver.companies (cik, ticker, name, sic, fiscal_year_end, role, successor_cik,
                              former_names, updated_at)
VALUES (%(cik)s, %(ticker)s, %(name)s, %(sic)s, %(fye)s, %(role)s, %(successor)s,
        %(former)s, now())
ON CONFLICT (cik) DO UPDATE SET
    ticker = EXCLUDED.ticker, name = EXCLUDED.name, sic = EXCLUDED.sic,
    fiscal_year_end = EXCLUDED.fiscal_year_end, role = EXCLUDED.role,
    successor_cik = EXCLUDED.successor_cik, former_names = EXCLUDED.former_names,
    updated_at = now()
"""


def sync_companies(conn: psycopg.Connection, client: EdgarClient) -> list[Submissions]:
    """Upsert silver.companies for every configured ticker (and its predecessor CIKs).
    Returns the submissions of every filer CIK, for list_filings."""
    tickers = load_tickers()
    ciks = resolve_ciks(client, tickers)
    predecessors = load_predecessor_ciks()
    subs: list[Submissions] = []
    for ticker in tickers:
        current = ciks[ticker]
        filers = [(current, "current", None)]
        filers += [(p, "predecessor", current) for p in predecessors.get(ticker, [])]
        for cik, role, successor in filers:
            s = Submissions(client, cik, ticker)
            c = s.company
            conn.execute(
                _UPSERT_COMPANY,
                {
                    "cik": c.cik,
                    "ticker": ticker,
                    "name": c.name,
                    "sic": c.sic,
                    "fye": c.fiscal_year_end,
                    "role": role,
                    "successor": successor,
                    "former": list(c.former_names),
                },
            )
            subs.append(s)
    return subs


# ----------------------------------------------------------------------------- listing
_UPSERT_MANIFEST = """
INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, report_date,
                                    primary_doc, items)
VALUES (%(acc)s, %(cik)s, %(form)s, %(filed)s, %(report)s, %(doc)s, %(items)s)
ON CONFLICT (accession_no) DO NOTHING
"""


def list_filings(conn: psycopg.Connection, client: EdgarClient) -> StepResult:
    """Add new filings of the configured forms to bronze.filing_manifest (status 'listed')."""
    cfg = pipeline_config()
    list_forms = set(cfg["list_forms"])
    want = {"10-K": int(cfg["annual_reports"]), "10-Q": int(cfg.get("quarterly_reports", 0))}
    result = StepResult()
    for s in sync_companies(conn, client):
        filings: dict[str, Filing] = {f.accession_no: f for f in s.filings(list_forms)}
        # Older reports may sit beyond the "recent" block (e.g. banks that file many
        # prospectuses).
        for form, n in want.items():
            if n and form in list_forms:
                for f in s.filings({form}, limit=n):
                    filings.setdefault(f.accession_no, f)
        for f in filings.values():
            result.rows_in += 1
            cur = conn.execute(
                _UPSERT_MANIFEST,
                {
                    "acc": f.accession_no,
                    "cik": f.cik,
                    "form": f.form,
                    "filed": f.filed_at,
                    "report": f.report_date,
                    "doc": f.primary_doc,
                    "items": list(f.items) or None,
                },
            )
            result.rows_out += cur.rowcount
    result.detail["new_filings"] = result.rows_out
    return result


# ----------------------------------------------------------------------------- download
_TO_DOWNLOAD = """
WITH ranked AS (
    SELECT m.*, c.ticker,
           row_number() OVER (PARTITION BY c.ticker, m.form
                              ORDER BY m.report_date DESC NULLS LAST, m.filed_at DESC) AS rn
    FROM bronze.filing_manifest m
    JOIN silver.companies c ON c.cik = m.cik
    WHERE m.form = ANY(%(forms)s) AND m.primary_doc IS NOT NULL
)
SELECT accession_no, cik, form, filed_at, report_date, primary_doc, items
FROM ranked
WHERE rn <= CASE WHEN form = '10-Q' THEN %(keep_q)s ELSE %(keep)s END AND status = 'listed'
ORDER BY filed_at
"""


def bronze_key(f: Filing, doc: str | None = None) -> str:
    """Object key of a filing's primary document, or of another document of it (`doc`)."""
    return f"bronze/filings/{f.cik}/{f.accession_no}/{doc or f.primary_doc}"


def _download_params(cfg: dict) -> dict:
    return {
        "forms": cfg["download_forms"],
        "keep": int(cfg["annual_reports"]),
        "keep_q": int(cfg.get("quarterly_reports", 0)),
    }


def pending_downloads(conn: psycopg.Connection) -> int:
    """Listed filings that download_filings would fetch (older ones stay listed for good)."""
    rows = conn.execute(_TO_DOWNLOAD, _download_params(pipeline_config())).fetchall()
    return len(rows)


def download_filings(conn: psycopg.Connection, client: EdgarClient) -> StepResult:
    """Download primary documents of the newest N original filings per company and form.
    Amendments (10-K/A) are listed but not downloaded: diffs prefer the original."""
    cfg = pipeline_config()
    rows = conn.execute(
        _TO_DOWNLOAD,
        _download_params(cfg),
    ).fetchall()
    result = StepResult(rows_in=len(rows))
    for r in rows:
        f = Filing(
            r["accession_no"],
            r["cik"],
            r["form"],
            r["filed_at"],
            r["report_date"],
            r["primary_doc"],
            tuple(r["items"] or ()),
        )
        key = bronze_key(f)
        try:
            got = client.fetch(f.document_url, key=key)
        except Exception as e:  # record the failure and continue with the other filings
            conn.execute(
                "UPDATE bronze.filing_manifest SET status='failed', error=%s, updated_at=now()"
                " WHERE accession_no=%s",
                (f"download: {e}", f.accession_no),
            )
            result.rows_rejected += 1
            continue
        conn.execute(
            "UPDATE bronze.filing_manifest SET status='downloaded', object_key=%s, sha256=%s,"
            " fetched_at=%s, error=NULL, updated_at=now() WHERE accession_no=%s",
            (key, got.sha256, got.fetched_at, f.accession_no),
        )
        result.rows_out += 1
    exhibits = download_exhibits(conn, client)
    result.detail["annual_report_exhibits"] = exhibits.rows_out
    return result


_TO_CHECK_EXHIBITS = """
SELECT accession_no, cik, form, filed_at, report_date, primary_doc, status
FROM bronze.filing_manifest
WHERE exhibits_checked_at IS NULL AND object_key IS NOT NULL AND form = ANY(%(forms)s)
ORDER BY filed_at
"""


def download_exhibits(conn: psycopg.Connection, client: EdgarClient) -> StepResult:
    """Read the index of every downloaded filing not checked yet (one request each, cached),
    and download its annual report exhibits (EX-13) next to the primary document. A filing
    that failed and now has an exhibit is queued for staging again ('downloaded')."""
    rows = conn.execute(
        _TO_CHECK_EXHIBITS, {"forms": pipeline_config()["download_forms"]}
    ).fetchall()
    result = StepResult(rows_in=len(rows))
    for r in rows:
        f = Filing(
            r["accession_no"], r["cik"], r["form"], r["filed_at"], r["report_date"],
            r["primary_doc"],
        )  # fmt: skip
        try:
            docs = [d for d in fetch_annual_report_docs(client, f) if d != f.primary_doc]
            for doc in docs:
                client.fetch(f.document_url.rsplit("/", 1)[0] + "/" + doc, key=bronze_key(f, doc))
        except Exception:  # the index is read again on the next run
            log.exception("could not read the exhibits of %s", f.accession_no)
            result.rows_rejected += 1
            continue
        requeue = bool(docs) and r["status"] == "failed"
        conn.execute(
            "UPDATE bronze.filing_manifest SET exhibit_docs=%s, exhibits_checked_at=now(),"
            " status = CASE WHEN %s THEN 'downloaded' ELSE status END, updated_at=now()"
            " WHERE accession_no=%s",
            (docs, requeue, f.accession_no),
        )
        if docs:
            result.rows_out += 1
            log.info("%s: annual report exhibit %s", f.accession_no, ", ".join(docs))
    return result


# ----------------------------------------------------------------------------- stage (write)
_INSERT_SECTION = """
INSERT INTO audit.filing_sections (accession_no, cik, form, fiscal_year, fiscal_period, item,
    title, text, char_count, text_hash, method, char_start, anchor, source_doc)
VALUES (%(acc)s, %(cik)s, %(form)s, %(fy)s, %(fp)s, %(item)s, %(title)s, %(text)s, %(n)s,
    %(hash)s, %(method)s, %(start)s, %(anchor)s, %(source)s)
RETURNING section_id
"""
_INSERT_CHUNK = """
INSERT INTO audit.chunks (section_id, ordinal, text, token_count, char_start, char_end,
    embedding, accession_no, cik, fiscal_year, fiscal_period, form, item)
VALUES (%s, %s, %s, %s, %s, %s, %s::vector, %s, %s, %s, %s, %s, %s)
"""


def _vec(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def clear_staged(conn: psycopg.Connection, accession_no: str) -> None:
    """Remove a filing's rows from the audit tables (staged sections, chunks, risk factors)."""
    conn.execute("DELETE FROM audit.filing_sections WHERE accession_no=%s", (accession_no,))
    conn.execute("DELETE FROM audit.risk_factors WHERE accession_no=%s", (accession_no,))
    conn.execute("DELETE FROM audit.risk_extractions WHERE accession_no=%s", (accession_no,))


_QUARTER_SQL = """
SELECT f.fiscal_year, f.fiscal_period
FROM ref.fiscal_calendar f
JOIN silver.companies c ON c.cik = f.cik
JOIN silver.companies me ON me.ticker = c.ticker
WHERE me.cik = %s AND f.fiscal_period IN ('Q1', 'Q2', 'Q3')
  AND abs(f.period_end - %s::date) <= 7
ORDER BY abs(f.period_end - %s::date)
LIMIT 1
"""


def fiscal_period_of(
    conn: psycopg.Connection, cik: str, form: str, report_date, fiscal_year_end: str | None
) -> tuple[int | None, str]:
    """(fiscal_year, fiscal_period) of a filing: "FY" for a 10-K; for a 10-Q the quarter from
    ref.fiscal_calendar (built from XBRL), or computed from the fiscal year end."""
    if report_date is None:
        return None, "FY"
    if not is_quarterly(form):
        return fiscal_year_for(report_date, fiscal_year_end), "FY"
    row = conn.execute(_QUARTER_SQL, (cik, report_date, report_date)).fetchone()
    if row:
        return row["fiscal_year"], row["fiscal_period"]
    return fiscal_quarter_for(report_date, fiscal_year_end or "1231")


def stage_filing(
    conn: psycopg.Connection,
    store: ObjectStore,
    embedder: Embedder,
    row: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[int, int]:
    """Parse, chunk and embed one downloaded 10-K or 10-Q into the audit tables (status
    'staged').
    Replaces any earlier staged copy; the published (silver) copy is untouched until the
    audit passes. Returns (sections, chunks)."""
    company = conn.execute(
        "SELECT ticker, name, fiscal_year_end FROM silver.companies WHERE cik=%s", (row["cik"],)
    ).fetchone()
    raw = store.get(row["object_key"])
    text = html_to_text(raw)
    form = row["form"]
    anchors = find_item_anchors_10q(raw) if is_quarterly(form) else find_item_anchors(raw)
    prefix = row["object_key"].rsplit("/", 1)[0]
    exhibits = [
        Document(html_to_text(store.get(f"{prefix}/{doc}"), keep_page_numbers=True), doc)
        for doc in row.get("exhibit_docs") or []
    ]
    sections = split_filing(
        form,
        text,
        min_chars=int(cfg["min_section_chars"]),
        pointer_items=sorted(embed_items(cfg, form) | set(required_items(cfg, form))),
        exhibits=exhibits,
    )
    noise = {None: repeated_noise_lines(text)}
    noise |= {d.name: repeated_noise_lines(d.text) for d in exhibits}
    cleaned = {k: clean_text(s.text, noise[s.source]) for k, s in sections.items()}

    fy, fp = fiscal_period_of(
        conn, row["cik"], form, row["report_date"], company["fiscal_year_end"]
    )
    searchable = embed_items(cfg, form)
    n_sections = n_chunks = 0
    with conn.transaction():
        clear_staged(conn, row["accession_no"])
        for item, sec in sections.items():
            body = cleaned[item]
            if not body:
                continue
            sid = conn.execute(
                _INSERT_SECTION,
                {
                    "acc": row["accession_no"],
                    "cik": row["cik"],
                    "form": row["form"],
                    "fy": fy,
                    "fp": fp,
                    "item": item,
                    "title": sec.title,
                    "text": body,
                    "n": len(body),
                    "hash": sec.text_hash,
                    "method": sec.method,
                    "start": sec.char_start,
                    # anchors are the primary document's; an exhibit section links to the file
                    "anchor": anchors.get(item) if sec.source is None else None,
                    "source": sec.source,
                },
            ).fetchone()["section_id"]
            n_sections += 1
            if item not in searchable:
                continue
            chunks = chunk_text(
                body,
                embedder.count_tokens,
                max_tokens=int(cfg["chunk_tokens"]),
                overlap_tokens=int(cfg["chunk_overlap_tokens"]),
            )
            if not chunks:
                continue
            period = f"FY{fy}" + (f" {fp}" if fp != "FY" else "")
            header = (
                f"{company['name']} ({company['ticker']}) {form} {period}, "
                f"{item_label(form, item)} {sec.title}\n"
            )
            vectors = embedder.embed_passages([header + c.text for c in chunks])
            with conn.cursor() as cur:
                cur.executemany(
                    _INSERT_CHUNK,
                    [
                        (
                            sid,
                            c.ordinal,
                            c.text,
                            c.token_count,
                            c.char_start,
                            c.char_end,
                            _vec(v),
                            row["accession_no"],
                            row["cik"],
                            fy,
                            fp,
                            form,
                            item,
                        )
                        for c, v in zip(chunks, vectors, strict=True)
                    ],
                )
            n_chunks += len(chunks)
        conn.execute(
            "UPDATE bronze.filing_manifest SET status='staged', error=NULL, updated_at=now()"
            " WHERE accession_no=%s",
            (row["accession_no"],),
        )
    return n_sections, n_chunks


def stage_filings(
    conn: psycopg.Connection, store: ObjectStore, embedder: Embedder, *, reprocess: bool = False
) -> StepResult:
    """Parse every downloaded filing into the audit tables. `reprocess` also redoes filings
    already published (after a parser change); they stay published until the new copy passes
    the audit."""
    cfg = pipeline_config()
    if reprocess:
        conn.execute(
            "UPDATE bronze.filing_manifest SET status='downloaded', updated_at=now()"
            " WHERE status='parsed' AND form = ANY(%s)",
            (cfg["download_forms"],),
        )
    rows = conn.execute(
        "SELECT * FROM bronze.filing_manifest WHERE status='downloaded' AND form = ANY(%s)"
        " ORDER BY filed_at",
        (cfg["download_forms"],),
    ).fetchall()
    result = StepResult(rows_in=len(rows))
    for row in rows:
        try:
            n_sec, n_chunks = stage_filing(conn, store, embedder, row, cfg)
        except Exception as e:  # unreadable document: record it and go on with the others
            conn.execute(
                "UPDATE bronze.filing_manifest SET status='failed', error=%s, updated_at=now()"
                " WHERE accession_no=%s",
                (f"parse: {type(e).__name__}: {e}"[:500], row["accession_no"]),
            )
            result.rows_rejected += 1
            result.detail.setdefault("rejected", {})[row["accession_no"]] = str(e)[:200]
            log.exception("could not parse %s", row["accession_no"])
            continue
        result.rows_out += 1
        result.detail.setdefault("chunks", {})[row["accession_no"]] = n_chunks
        log.info("staged %s: %d sections, %d chunks", row["accession_no"], n_sec, n_chunks)
    return result
