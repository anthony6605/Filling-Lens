"""POST /ask, text route: scope -> filtered search -> cited answer -> guard -> log."""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from html import escape
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from filinglens.copilot.guard import NOT_ANSWERED, GuardResult, check_answer
from filinglens.copilot.retrieve import RetrievedChunk, search
from filinglens.copilot.scope import Scope, resolve_scope
from filinglens.embed.embedder import Embedder
from filinglens.llm.client import LlmClient


@dataclass
class Citation:
    ref: str
    chunk_id: int
    ticker: str
    company: str
    form: str
    fiscal_year: int
    item: str
    section_title: str
    accession_no: str
    sec_url: str
    snippet: str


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
    citations: list[Citation] = field(default_factory=list)
    cost_usd: float = 0.0
    latency_ms: int = 0
    llm_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_context(chunks: list[RetrievedChunk]) -> str:
    parts = ["<context>"]
    for c in chunks:
        parts.append(
            f'<chunk id="{c.ref}" company="{escape(c.company)} ({c.ticker})" form="{c.form}"'
            f' fiscal_year="{c.fiscal_year}" item="{c.item}"'
            f' section="{escape(c.section_title)}">\n{c.text}\n</chunk>'
        )
    parts.append("</context>")
    return "\n".join(parts)


def _citations(ids: list[int], chunks: list[RetrievedChunk]) -> list[Citation]:
    by_id = {c.chunk_id: c for c in chunks}
    out = []
    for i in ids:
        c = by_id.get(i)
        if c is None:
            continue
        snippet = c.text[:300] + ("…" if len(c.text) > 300 else "")
        out.append(
            Citation(c.ref, c.chunk_id, c.ticker, c.company, c.form, c.fiscal_year, c.item,
                     c.section_title, c.accession_no, c.sec_url, snippet)
        )  # fmt: skip
    return out


def _log_answer(conn: psycopg.Connection, r: AskResult, chunk_ids: list[int]) -> None:
    conn.execute(
        """
        INSERT INTO ops.answers (answer_id, question, route, companies, fiscal_years, chunk_ids,
            fact_refs, answer, citations, guard_passed, latency_ms)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            r.answer_id, r.question, r.route, r.companies, r.fiscal_years, chunk_ids, [],
            r.answer, Jsonb([asdict(c) for c in r.citations]), r.verified, r.latency_ms,
        ),
    )  # fmt: skip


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
    scope: Scope = resolve_scope(conn, question, tickers=tickers, fiscal_years=fiscal_years)
    result = AskResult(
        answer_id=str(uuid.uuid4()),
        question=question,
        answer="",
        route="text",
        verified=False,
        guard_errors=[],
        companies=[c.ticker for c in scope.companies],
        fiscal_years=list(scope.fiscal_years),
    )
    chunks: list[RetrievedChunk] = []
    if not scope.companies:
        result.route = "needs_company"
        result.answer = (
            "Please name a company covered by FilingLens (by ticker or name), for example: "
            '"What does Apple say about supply-chain risk in its latest 10-K?"'
        )
    else:
        chunks = search(conn, embedder, question, scope)
        result.fiscal_years = sorted({c.fiscal_year for c in chunks}) or result.fiscal_years
        if not chunks:
            result.route = "no_data"
            result.answer = "No parsed 10-K matches that company and fiscal year yet."
    if chunks:
        context = {c.chunk_id: c.text for c in chunks}
        user = {"role": "user", "content": f"{build_context(chunks)}\n\nQuestion: {question}"}
        messages: list[dict[str, Any]] = [user]
        cost = Decimal(0)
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
            guard = check_answer(result.answer, context, question)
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
                    f'If the chunks cannot support it, reply exactly: "{NOT_ANSWERED}"',
                },
            ]
        result.verified = guard.passed
        result.guard_errors = guard.errors
        result.citations = _citations(guard.cited_ids, chunks)
        result.cost_usd = float(cost)
    result.latency_ms = int((time.monotonic() - t0) * 1000)
    _log_answer(conn, result, [c.chunk_id for c in chunks])
    return result
