"""POST /ask: route -> numbers (SQL) and/or filtered text search -> cited answer -> guard -> log.

Routes:
- numbers: facts from gold (financials, quarterly or annual, and risk-factor counts) only
- text: chunks from the filings only
- both: facts and chunks
- out_of_scope: a fixed reply, no answer call (investment advice, predictions, unrelated)
- needs_company / no_data: fixed replies when nothing can be looked up

A question about what changed in the latest 10-K (the router's `what_changed`) also gets the
published comparison with the previous 10-K: new / removed / rewritten risk factors, changed
paragraphs and section statistics, with the same r:/p:/s: ids the what-changed report uses.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from html import escape
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from filinglens.changes.detector import changes_config
from filinglens.changes.explain import ChangeContext, build_change_context
from filinglens.copilot.guard import NOT_ANSWERED, GuardResult, check_answer
from filinglens.copilot.numbers import NumberFact, build_numbers_context, fetch_numbers
from filinglens.copilot.retrieve import RetrievedChunk, search
from filinglens.copilot.router import RoutePlan, route_question
from filinglens.copilot.scope import Company, Scope
from filinglens.embed.embedder import Embedder
from filinglens.llm.client import LlmClient
from filinglens.parse.sections import item_label

OUT_OF_SCOPE = (
    "FilingLens only summarizes what companies report in their SEC filings. It does not give "
    "investment advice, price targets or predictions. Try asking what a filing says, for "
    'example: "What risks does Apple list in its latest 10-K?"'
)
NEEDS_COMPANY = (
    "Please name a company covered by FilingLens (by ticker or name), for example: "
    '"What does Apple say about supply-chain risk in its latest 10-K?"'
)
NO_DATA = "No filing data matches that company and fiscal year yet."


@dataclass
class Citation:
    ref: str
    kind: str  # chunk | fact | change
    ticker: str
    company: str
    fiscal_year: int
    sec_url: str | None
    # chunks
    chunk_id: int | None = None
    form: str | None = None
    item: str | None = None
    section_title: str | None = None
    accession_no: str | None = None
    snippet: str | None = None
    # facts (period also for chunks: FY2026, FY2027 Q1)
    metric: str | None = None
    value: str | None = None
    period: str | None = None
    # changes: new | removed | rewritten (risk factors), added | removed | rewritten
    # (paragraphs), stat (section statistics)
    change: str | None = None


@dataclass
class AskResult:
    answer_id: str
    question: str
    answer: str
    route: str
    verified: bool
    guard_errors: list[str]
    companies: list[str]
    fiscal_years: list[int]
    metrics: list[str] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    numbers: list[dict[str, Any]] = field(default_factory=list)
    route_source: str = "llm"
    cost_usd: float = 0.0
    latency_ms: int = 0
    llm_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_context(chunks: list[RetrievedChunk]) -> str:
    if not chunks:
        return ""
    parts = ["<context>"]
    for c in chunks:
        parts.append(
            f'<chunk id="{c.ref}" company="{escape(c.company)} ({c.ticker})" form="{c.form}"'
            f' period="{c.period}" item="{item_label(c.form, c.item)}"'
            f' section="{escape(c.section_title)}">\n{c.text}\n</chunk>'
        )
    parts.append("</context>")
    return "\n".join(parts)


def _chunk_citations(ids: list[int], chunks: list[RetrievedChunk]) -> list[Citation]:
    by_id = {c.chunk_id: c for c in chunks}
    out = []
    for i in ids:
        c = by_id.get(i)
        if c is None:
            continue
        snippet = c.text[:300] + ("…" if len(c.text) > 300 else "")
        out.append(
            Citation(ref=c.ref, kind="chunk", ticker=c.ticker, company=c.company,
                     fiscal_year=c.fiscal_year, sec_url=c.sec_url, chunk_id=c.chunk_id,
                     form=c.form, item=c.item, section_title=c.section_title,
                     accession_no=c.accession_no, snippet=snippet, period=c.period)
        )  # fmt: skip
    return out


def _fact_citations(refs: list[str], facts: list[NumberFact]) -> list[Citation]:
    by_ref = {f.ref: f for f in facts}
    out = []
    for r in refs:
        f = by_ref.get(r)
        if f is None:
            continue
        out.append(
            Citation(ref=f.ref, kind="fact", ticker=f.ticker, company=f.company,
                     fiscal_year=f.fiscal_year, sec_url=f.sec_url, accession_no=f.accession_no,
                     metric=f.label, value=f.display, period=f.period)
        )  # fmt: skip
    return out


_LATEST_CHANGE_SQL = """
SELECT accession_no, fiscal_year FROM silver.filing_changes
WHERE ticker = %(ticker)s AND (cardinality(%(years)s::int[]) = 0 OR fiscal_year = ANY(%(years)s))
ORDER BY fiscal_year DESC LIMIT 1
"""


@dataclass
class _Changes:
    text: str = ""
    sources: dict[str, str] = field(default_factory=dict)
    facts: list[NumberFact] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    fiscal_years: set[int] = field(default_factory=set)


def fetch_changes(
    conn: psycopg.Connection, companies: list[Company], fiscal_years: list[int]
) -> _Changes:
    """The published comparison of each company's latest (or named-year) 10-K with the one
    before it, as one <changes> block with ids that don't collide across companies."""
    out = _Changes()
    blocks: list[str] = []
    cfg = changes_config()
    next_id = 1
    for company in companies:
        row = conn.execute(
            _LATEST_CHANGE_SQL, {"ticker": company.ticker, "years": list(fiscal_years)}
        ).fetchone()
        if row is None:
            continue
        ctx: ChangeContext = build_change_context(conn, row["accession_no"], cfg, first_id=next_id)
        if not ctx.sources and not ctx.facts:
            continue
        used = [int(r.split(":")[1]) for r in ctx.sources]
        next_id = max(used, default=next_id - 1) + 1
        blocks.append(ctx.body)
        out.sources |= ctx.sources
        out.facts += list(ctx.facts.values())
        out.fiscal_years.add(row["fiscal_year"])
        for ref, cit in ctx.citations.items():
            if cit.get("kind") == "fact":
                continue
            text = ctx.sources[ref]
            out.citations.append(
                Citation(ref=ref, kind="change", ticker=company.ticker, company=company.name,
                         fiscal_year=cit.get("fiscal_year") or row["fiscal_year"],
                         sec_url=cit.get("sec_url"), accession_no=row["accession_no"],
                         item=cit.get("item") or ("1A" if cit["kind"] == "risk" else None),
                         snippet=text[:300] + ("…" if len(text) > 300 else ""),
                         change=cit.get("change") or cit["kind"], period=f"FY{row['fiscal_year']}")
            )  # fmt: skip
    if blocks:
        out.text = "<changes>\n" + "\n\n".join(blocks) + "\n</changes>"
    return out


def _log_answer(
    conn: psycopg.Connection, r: AskResult, chunk_ids: list[int], fact_refs: list[str]
) -> None:
    conn.execute(
        """
        INSERT INTO ops.answers (answer_id, question, route, companies, fiscal_years, chunk_ids,
            fact_refs, answer, citations, guard_passed, latency_ms)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            r.answer_id, r.question, r.route, r.companies, r.fiscal_years, chunk_ids, fact_refs,
            r.answer, Jsonb([asdict(c) for c in r.citations]), r.verified, r.latency_ms,
        ),
    )  # fmt: skip


def _fact_row(f: NumberFact) -> dict[str, Any]:
    return {
        "ref": f.ref, "ticker": f.ticker, "metric": f.metric, "label": f.label,
        "fiscal_year": f.fiscal_year, "value": float(f.value), "unit": f.unit,
        "display": f.display, "period": f.period, "sec_url": f.sec_url,
    }  # fmt: skip


def answer_question(
    conn: psycopg.Connection,
    llm: LlmClient,
    embedder: Embedder,
    question: str,
    *,
    tickers: list[str] | None = None,
    fiscal_years: list[int] | None = None,
) -> AskResult:
    t0 = time.monotonic()
    plan: RoutePlan = route_question(
        conn, llm, question, tickers=tickers, fiscal_years=fiscal_years
    )
    cost = plan.cost_usd
    result = AskResult(
        answer_id=str(uuid.uuid4()),
        question=question,
        answer="",
        route=plan.route,
        verified=False,
        guard_errors=[],
        companies=[c.ticker for c in plan.companies],
        fiscal_years=list(plan.fiscal_years),
        metrics=list(plan.metrics),
        route_source=plan.source,
        llm_calls=plan.llm_calls,
    )
    facts: list[NumberFact] = []
    chunks: list[RetrievedChunk] = []
    changes = _Changes()
    if plan.route == "out_of_scope":
        result.answer = OUT_OF_SCOPE
        result.verified = True
    elif not plan.companies:
        result.route = "needs_company"
        result.answer = NEEDS_COMPANY
    else:
        if plan.route in ("numbers", "both"):
            facts = fetch_numbers(
                conn, plan.companies, plan.metrics,
                fiscal_years=plan.fiscal_years, last_n_years=plan.last_n_years,
                quarters=plan.quarters, quarterly=plan.forms == ["10-Q"],
            )  # fmt: skip
            if not facts and plan.route == "numbers" and not plan.what_changed:
                plan.route = result.route = "text"  # try the filing text instead
        if plan.route in ("text", "both"):
            scope = Scope(
                tuple(plan.companies), tuple(plan.fiscal_years), tuple(plan.items),
                forms=tuple(plan.forms), quarters=tuple(plan.quarters),
            )  # fmt: skip
            chunks = search(conn, embedder, question, scope)
        if plan.what_changed:
            changes = fetch_changes(conn, plan.companies, plan.fiscal_years)
            known = {f.ref for f in facts}
            facts += [f for f in changes.facts if f.ref not in known]
        years = (
            {f.fiscal_year for f in facts} | {c.fiscal_year for c in chunks} | changes.fiscal_years
        )
        result.fiscal_years = sorted(years) or result.fiscal_years
        if not facts and not chunks and not changes.text:
            result.route = "no_data"
            result.answer = NO_DATA

    if facts or chunks or changes.text:
        context = {c.chunk_id: c.text for c in chunks}
        fact_map = {f.ref: f for f in facts}
        blocks = (build_numbers_context(facts), build_context(chunks), changes.text)
        sources = "\n\n".join(b for b in blocks if b)
        user = {"role": "user", "content": f"{sources}\n\nQuestion: {question}"}
        messages: list[dict[str, Any]] = [user]
        guard = GuardResult(passed=False)
        for attempt in range(2):
            r = llm.complete("answer", messages=messages)
            cost += r.cost_usd
            result.llm_calls += 1
            if r.stop_reason == "refusal":
                result.answer = "The request was declined."
                guard = GuardResult(passed=False, errors=["model refused"])
                break
            result.answer = r.text.strip()
            guard = check_answer(result.answer, context, question, fact_map, changes.sources)
            if guard.passed or attempt == 1:
                break
            messages = [
                user,
                {"role": "assistant", "content": r.text},
                {
                    "role": "user",
                    "content": "Your answer failed these checks:\n- "
                    + "\n- ".join(guard.errors)
                    + "\nRewrite the whole answer so it follows the rules. "
                    f'If the sources cannot support it, reply exactly: "{NOT_ANSWERED}"',
                },
            ]
        result.verified = guard.passed
        result.guard_errors = guard.errors
        cited = set(guard.cited_sources)
        result.citations = (
            _fact_citations(guard.cited_facts, facts)
            + _chunk_citations(guard.cited_ids, chunks)
            + [c for c in changes.citations if c.ref in cited]
        )
        result.numbers = [_fact_row(f) for f in facts]
    result.cost_usd = float(cost if isinstance(cost, Decimal) else Decimal(cost))
    result.latency_ms = int((time.monotonic() - t0) * 1000)
    _log_answer(conn, result, [c.chunk_id for c in chunks], [f.ref for f in facts])
    return result
