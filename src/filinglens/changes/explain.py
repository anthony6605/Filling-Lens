"""Explain a detected change set with the LLM (build plan 9.2, "Explain").

Only the differences found by the detector are sent, never the whole filing: new, removed and
reworded risk factors, the most substantial added/removed/rewritten paragraphs, per-section
counts and the number moves. Each item gets a local id (r:1, p:2, s:3, and the copilot's fact
ids), the report must cite them, and the guard checks it: every cited id exists, and every
number matches a fact or appears in the cited text. Local ids keep the request identical when
the same filing is re-published with new database ids, so the LLM cache still applies.

The report goes through Write-Audit-Publish too: it is written to audit.change_reports, and
only a report that passes the guard (after one retry) is published to silver.change_reports.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from html import escape
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from filinglens.changes.number_moves import fetch_moves
from filinglens.copilot.guard import GuardResult, check_report
from filinglens.copilot.numbers import NumberFact, build_numbers_context
from filinglens.copilot.scope import load_companies
from filinglens.llm.budget import BudgetExceededError
from filinglens.llm.client import LlmClient, PreparedRequest
from filinglens.pipeline.ingest import StepResult

log = logging.getLogger(__name__)

TASK = "explain_changes"
ITEM_ORDER = ["1A", "7", "3", "1", "7A"]
MAX_RISKS_PER_KIND = 30


@dataclass
class ChangeContext:
    accession_no: str
    ticker: str
    content: str  # the user message
    body: str = ""  # the sources part of the message, without the instruction
    sources: dict[str, str] = field(default_factory=dict)  # r:1 / p:2 / s:3 -> text
    facts: dict[str, NumberFact] = field(default_factory=dict)
    citations: dict[str, dict[str, Any]] = field(default_factory=dict)  # ref -> what it is


def _doc_url(cik: str, accession_no: str, primary_doc: str | None, anchor: str | None) -> str:
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no.replace('-', '')}/"
    if primary_doc:
        url += primary_doc
        if anchor:
            url += f"#{anchor}"
    return url


def _cut(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _section_meta(conn: psycopg.Connection, accession_no: str) -> dict[str, dict[str, Any]]:
    return {
        r["item"]: dict(r)
        for r in conn.execute(
            "SELECT s.item, s.title, s.anchor, s.cik,"
            " coalesce(s.source_doc, m.primary_doc) AS primary_doc FROM silver.filing_sections s"
            " JOIN bronze.filing_manifest m USING (accession_no) WHERE s.accession_no = %s",
            (accession_no,),
        )
    }


_RISKS_SQL = """
SELECT rc.change_type, rc.similarity,
       cur.risk_id, cur.title, cur.summary, cur.category,
       pr.risk_id AS prior_risk_id, pr.title AS prior_title, pr.summary AS prior_summary,
       pr.category AS prior_category
FROM silver.risk_changes rc
LEFT JOIN silver.risk_factors cur ON cur.risk_id = rc.risk_id
LEFT JOIN silver.risk_factors pr ON pr.risk_id = rc.prior_risk_id
WHERE rc.accession_no = %s AND rc.change_type <> 'unchanged'
ORDER BY array_position(ARRAY['new', 'removed', 'rewritten'], rc.change_type),
         coalesce(cur.ordinal, pr.ordinal)
"""


def build_change_context(
    conn: psycopg.Connection, accession_no: str, cfg: dict[str, Any], *, first_id: int = 1
) -> ChangeContext:
    """`first_id` numbers the r:/p:/s: ids from there, so the comparisons of several
    companies can share one prompt (Ask)."""
    ex = cfg["explain"]
    off = first_id - 1
    fc = conn.execute(
        "SELECT * FROM silver.filing_changes WHERE accession_no = %s", (accession_no,)
    ).fetchone()
    if fc is None:
        raise KeyError(f"no comparison stored for {accession_no}")
    companies = load_companies(conn)
    company = companies.get(fc["ticker"])
    name = company.name if company else fc["ticker"]
    new_meta = _section_meta(conn, accession_no)
    old_meta = _section_meta(conn, fc["prior_accession_no"])
    ctx = ChangeContext(accession_no, fc["ticker"], "")

    def url(item: str, *, prior: bool = False) -> str:
        meta = (old_meta if prior else new_meta).get(item) or {}
        acc = fc["prior_accession_no"] if prior else accession_no
        return _doc_url(fc["cik"] if not meta else meta["cik"], acc, meta.get("primary_doc"),
                        meta.get("anchor"))  # fmt: skip

    def item_name(item: str) -> str:
        title = (new_meta.get(item) or old_meta.get(item) or {}).get("title")
        return f"Item {item} ({title})" if title else f"Item {item}"

    fy, pfy = fc["fiscal_year"], fc["prior_fiscal_year"]
    parts = [
        f"Company: {name} ({fc['ticker']}). The 10-K for FY{fy} compared with the 10-K for FY{pfy}."
    ]

    # section statistics
    stat_lines = []
    stats = fc["section_stats"] or {}
    for n, item in enumerate([i for i in ITEM_ORDER if i in stats], start=first_id):
        s = stats[item]
        ref = f"s:{n}"
        text = (
            f"{item_name(item)}: {s['same']} paragraphs unchanged, {s['rewritten']} rewritten,"
            f" {s['added']} added, {s['removed']} removed."
        )
        ctx.sources[ref] = text
        ctx.citations[ref] = {"kind": "stat", "item": item, "text": text, "sec_url": url(item)}
        stat_lines.append(f'<stat id="{ref}">{escape(text)}</stat>')
    if stat_lines:
        parts.append("<section_stats>\n" + "\n".join(stat_lines) + "\n</section_stats>")

    # risk factors
    risk_lines: list[str] = []
    per_kind: dict[str, int] = {}
    for r in conn.execute(_RISKS_SQL, (accession_no,)):
        kind = r["change_type"]
        per_kind[kind] = per_kind.get(kind, 0) + 1
        if per_kind[kind] > MAX_RISKS_PER_KIND:
            continue
        ref = f"r:{len(risk_lines) + 1 + off}"
        if kind == "removed":
            text = f"{r['prior_title']}. {r['prior_summary']}"
            category = r["prior_category"]
        elif kind == "new":
            text = f"{r['title']}. {r['summary']}"
            category = r["category"]
        else:
            text = (
                f"Now: {r['title']}. {r['summary']} Before: {r['prior_title']}."
                f" {r['prior_summary']}"
            )
            category = r["category"]
        ctx.sources[ref] = text
        ctx.citations[ref] = {
            "kind": "risk", "change": kind, "category": category,
            "risk_id": r["risk_id"], "prior_risk_id": r["prior_risk_id"],
            "title": r["title"] or r["prior_title"], "prior_title": r["prior_title"],
            "fiscal_year": pfy if kind == "removed" else fy,
            "sec_url": url("1A", prior=kind == "removed"),
        }  # fmt: skip
        risk_lines.append(
            f'<risk id="{ref}" change="{kind}" category="{category}">{escape(text)}</risk>'
        )
    if risk_lines:
        parts.append("<risk_factors>\n" + "\n".join(risk_lines) + "\n</risk_factors>")

    # paragraphs: the most substantial changes, taken round-robin across items
    rows = conn.execute(
        "SELECT item, change_type, old_text, new_text, similarity FROM silver.section_changes"
        " WHERE accession_no = %s"
        " ORDER BY item, greatest(length(coalesce(new_text, '')), length(coalesce(old_text, '')))"
        " DESC",
        (accession_no,),
    ).fetchall()
    queues = {i: [r for r in rows if r["item"] == i] for i in ITEM_ORDER}
    picked: list[dict[str, Any]] = []
    while len(picked) < int(ex["max_paragraphs"]) and any(queues.values()):
        for item in ITEM_ORDER:
            if queues[item] and len(picked) < int(ex["max_paragraphs"]):
                picked.append(queues[item].pop(0))
    limit = int(ex["max_paragraph_chars"])
    para_lines = []
    for n, r in enumerate(picked, start=first_id):
        ref = f"p:{n}"
        kind = r["change_type"]
        if kind == "rewritten":
            text = f"Before: {_cut(r['old_text'], limit)} After: {_cut(r['new_text'], limit)}"
        else:
            text = _cut(r["new_text"] if kind == "added" else r["old_text"], limit)
        ctx.sources[ref] = text
        ctx.citations[ref] = {
            "kind": "paragraph", "change": kind, "item": r["item"],
            "section": item_name(r["item"]), "text": text,
            "fiscal_year": pfy if kind == "removed" else fy,
            "sec_url": url(r["item"], prior=kind == "removed"),
        }  # fmt: skip
        para_lines.append(
            f'<paragraph id="{ref}" item="{r["item"]}" change="{kind}">{escape(text)}</paragraph>'
        )
    if para_lines:
        parts.append("<paragraphs>\n" + "\n".join(para_lines) + "\n</paragraphs>")

    # number moves (fresh from gold, with the copilot's fact ids)
    if company:
        moves = fetch_moves(
            conn, company, fy, margin_pp=float(cfg["margin_move_pp"]),
            growth_pp=float(cfg["growth_move_pp"]),
        )  # fmt: skip
        facts = [f for m in moves for f in m.facts]
        for f in facts:
            ctx.facts[f.ref] = f
            ctx.citations[f.ref] = {
                "kind": "fact", "metric": f.label, "value": f.display, "period": f.period,
                "fiscal_year": f.fiscal_year, "sec_url": f.sec_url,
            }  # fmt: skip
        if facts:
            parts.append(build_numbers_context(list(dict.fromkeys(facts))))
    ctx.body = "\n\n".join(parts)
    ctx.content = ctx.body + "\n\nWrite the what-changed report."
    return ctx


@dataclass
class ExplainOutcome:
    accession_no: str
    published: bool
    report: str
    errors: list[str]
    cost_usd: Decimal
    n_calls: int


def explain_filing(
    conn: psycopg.Connection,
    llm: LlmClient,
    accession_no: str,
    cfg: dict[str, Any],
    *,
    use_cache: bool = True,
) -> ExplainOutcome:
    """`use_cache=False` when retrying a blocked report: the cached reply is the one the guard
    rejected."""
    ctx = build_change_context(conn, accession_no, cfg)
    user = {"role": "user", "content": ctx.content}
    messages: list[dict[str, Any]] = [user]
    cost, calls = Decimal(0), 0
    guard = GuardResult(passed=False)
    report, model, version = "", None, None
    for attempt in range(2):
        r = llm.complete(TASK, messages=messages, accession_no=accession_no, use_cache=use_cache)
        cost += r.cost_usd
        calls += 1
        model, version = r.model, r.prompt_version
        if r.stop_reason != "end_turn":
            guard = GuardResult(passed=False, errors=[f"stop_reason {r.stop_reason}"])
            report = r.text.strip()
            break
        report = r.text.strip()
        guard = check_report(report, ctx.sources, ctx.facts)
        if guard.passed or attempt == 1:
            break
        messages = [
            user,
            {"role": "assistant", "content": r.text},
            {
                "role": "user",
                "content": "Your report failed these checks:\n- "
                + "\n- ".join(guard.errors)
                + "\nRewrite the whole report so it follows the rules.",
            },
        ]
    cited = [*guard.cited_sources, *guard.cited_facts]
    citations = {ref: ctx.citations[ref] for ref in cited if ref in ctx.citations}
    with conn.transaction():
        conn.execute(
            "INSERT INTO audit.change_reports (accession_no, report, citations, guard_errors,"
            " model, prompt_version, cost_usd, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, now())"
            " ON CONFLICT (accession_no) DO UPDATE SET report = EXCLUDED.report,"
            " citations = EXCLUDED.citations, guard_errors = EXCLUDED.guard_errors,"
            " model = EXCLUDED.model, prompt_version = EXCLUDED.prompt_version,"
            " cost_usd = EXCLUDED.cost_usd, created_at = now()",
            (accession_no, report, Jsonb(citations), guard.errors, model, version, cost),
        )
        if guard.passed:
            conn.execute(
                "INSERT INTO silver.change_reports (accession_no, report, citations, model,"
                " prompt_version, cost_usd) VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (accession_no) DO UPDATE SET report = EXCLUDED.report,"
                " citations = EXCLUDED.citations, model = EXCLUDED.model,"
                " prompt_version = EXCLUDED.prompt_version, cost_usd = EXCLUDED.cost_usd,"
                " published_at = now()",
                (accession_no, report, Jsonb(citations), model, version, cost),
            )
            conn.execute(
                "DELETE FROM audit.change_reports WHERE accession_no = %s", (accession_no,)
            )
    return ExplainOutcome(accession_no, guard.passed, report, guard.errors, cost, calls)


_TO_EXPLAIN_SQL = """
SELECT fc.accession_no, fc.ticker, fc.fiscal_year
FROM silver.filing_changes fc
LEFT JOIN silver.change_reports cr ON cr.accession_no = fc.accession_no
LEFT JOIN audit.change_reports ar ON ar.accession_no = fc.accession_no
WHERE cr.accession_no IS NULL
  AND (%(retry)s OR ar.accession_no IS NULL OR ar.created_at < fc.detected_at)
  AND (NOT %(latest)s OR fc.fiscal_year = (SELECT max(f2.fiscal_year) FROM silver.filing_changes f2
                                           WHERE f2.ticker = fc.ticker))
ORDER BY fc.ticker, fc.fiscal_year
"""


def batch_requests(
    conn: psycopg.Connection,
    llm: LlmClient,
    cfg: dict[str, Any],
    *,
    latest_only: bool | None = None,
) -> list[PreparedRequest]:
    """The first request of every report explain_changes would write, for a Message Batch."""
    latest = cfg["explain"]["latest_only"] if latest_only is None else latest_only
    rows = conn.execute(_TO_EXPLAIN_SQL, {"retry": False, "latest": bool(latest)}).fetchall()
    out = []
    for r in rows:
        ctx = build_change_context(conn, r["accession_no"], cfg)
        out.append(
            llm.prepare(
                TASK,
                messages=[{"role": "user", "content": ctx.content}],
                accession_no=r["accession_no"],
            )
        )
    return out


def explain_changes(
    conn: psycopg.Connection,
    llm: LlmClient,
    cfg: dict[str, Any],
    *,
    latest_only: bool | None = None,
    retry_blocked: bool = False,
) -> StepResult:
    """Write reports for comparisons that have none. A report blocked by the guard is not
    retried (and paid for) again until the comparison changes, unless `retry_blocked`."""
    latest = cfg["explain"]["latest_only"] if latest_only is None else latest_only
    rows = conn.execute(
        _TO_EXPLAIN_SQL, {"retry": retry_blocked, "latest": bool(latest)}
    ).fetchall()
    result = StepResult(rows_in=len(rows))
    cost = Decimal(0)
    for row in rows:
        try:
            out = explain_filing(conn, llm, row["accession_no"], cfg, use_cache=not retry_blocked)
        except BudgetExceededError as e:
            result.detail["stopped"] = f"budget: {e}"
            break
        cost += out.cost_usd
        key = f"{row['ticker']} FY{row['fiscal_year']}"
        if out.published:
            result.rows_out += 1
        else:
            result.rows_rejected += 1
            result.detail.setdefault("blocked", {})[key] = out.errors[:5]
        state = "published" if out.published else "BLOCKED"
        log.info("%s report: %s, %d call(s), $%.4f", key, state, out.n_calls, out.cost_usd)
    result.detail["cost_usd"] = float(cost)
    return result
