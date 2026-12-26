"""Risk-factor extraction from Item 1A, with structured outputs (build plan 9.1).

For each staged 10-K: send the Item 1A chunks to the `extract_risks` task (Haiku), get back
`{risks: [{title, category, summary, chunk_ids}]}` and write the rows to audit.risk_factors.
The audit step (filinglens.pipeline.wap) validates them again before anything is published.

- The prompt numbers chunks 1..n within the filing instead of using database ids, so the
  request (and its cache key) depends only on the text: re-parsing an unchanged filing gives
  new chunk ids but the same request, which the LLM client answers from its cache for free.
- A long Item 1A is sent in parts of at most `max_chars` characters (whole chunks), and a reply
  cut off by max_tokens is retried on the two halves of its part.
- A reply that fails validation is retried once with the errors listed. Whatever comes back
  the second time is stored as is; the audit decides whether the filing can be published.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import psycopg
from pydantic import ValidationError

from filinglens.llm.budget import BudgetExceededError
from filinglens.llm.client import LlmClient, PreparedRequest
from filinglens.llm.schemas import MAX_TITLE_CHARS, RISK_EXTRACTION_SCHEMA, RiskFactor
from filinglens.pipeline.ingest import StepResult, pipeline_config

log = logging.getLogger(__name__)

TASK = "extract_risks"
DEFAULT_MAX_CHARS = 160_000  # about 40K tokens of filing text per call
MAX_SPLITS = 3  # halving depth for replies cut off by max_tokens


@dataclass(frozen=True)
class ChunkIn:
    chunk_id: int
    text: str


@dataclass(frozen=True)
class FilingInfo:
    accession_no: str
    cik: str
    ticker: str
    company: str
    form: str
    fiscal_year: int | None


@dataclass
class Extraction:
    risks: list[dict[str, Any]] = field(default_factory=list)  # chunk_ids are database ids
    errors: list[str] = field(default_factory=list)  # problems left after the retry
    failed: str | None = None  # the call itself failed (refusal, unparseable reply)
    n_calls: int = 0
    cost_usd: Decimal = Decimal(0)
    prompt_version: str | None = None
    model: str | None = None


def split_parts(chunks: Sequence[ChunkIn], max_chars: int) -> list[list[ChunkIn]]:
    """Consecutive groups of whole chunks, each at most `max_chars` (a single longer chunk
    stays alone)."""
    parts: list[list[ChunkIn]] = []
    current: list[ChunkIn] = []
    size = 0
    for c in chunks:
        if current and size + len(c.text) > max_chars:
            parts.append(current)
            current, size = [], 0
        current.append(c)
        size += len(c.text)
    if current:
        parts.append(current)
    return parts


def build_message(info: FilingInfo, chunks: Sequence[ChunkIn], *, part: str = "") -> str:
    fy = f"FY{info.fiscal_year}" if info.fiscal_year else "latest"
    head = f"{info.company} ({info.ticker}), {info.form} for {fy}, Item 1A Risk Factors{part}."
    body = "\n".join(f'<chunk id="{i}">\n{c.text}\n</chunk>' for i, c in enumerate(chunks, start=1))
    return f"{head}\n\n{body}"


def shorten_title(title: Any, limit: int = MAX_TITLE_CHARS) -> Any:
    """Cut an over-long heading at a word boundary (headings are copied from the filing and a
    few run to several sentences). Formatting only: the words are the filing's."""
    if not isinstance(title, str):
        return title
    title = " ".join(title.split())
    if len(title) <= limit:
        return title
    return title[: limit - 3].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def parse_reply(text: str, n_chunks: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse the JSON reply. Returns the risks as given (local chunk ids; over-long titles
    shortened) and the problems found: schema violations and chunk ids outside 1..n."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return [], [f"The reply is not valid JSON: {e}"]
    raw = data.get("risks") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return [], ['The reply has no "risks" list.']
    errors: list[str] = []
    for n, risk in enumerate(raw, start=1):
        if isinstance(risk, dict) and "title" in risk:
            risk["title"] = shorten_title(risk["title"])
        label = f"Risk {n}"
        if isinstance(risk, dict) and risk.get("title"):
            label += f' ("{str(risk["title"])[:60]}")'
        try:
            RiskFactor.model_validate(risk)
        except ValidationError as e:
            for err in e.errors():
                loc = ".".join(str(x) for x in err["loc"]) or "risk"
                errors.append(f"{label}: {loc}: {err['msg']}")
            continue
        bad = [i for i in risk["chunk_ids"] if not 1 <= int(i) <= n_chunks]
        if bad:
            errors.append(f"{label}: chunk ids {bad} are not between 1 and {n_chunks}.")
    if not raw:
        errors.append("The reply lists no risk factors.")
    return raw, errors


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(t).lower()).strip()


def _to_db_ids(risk: dict[str, Any], chunks: Sequence[ChunkIn]) -> dict[str, Any]:
    ids = []
    for i in risk.get("chunk_ids") or []:
        try:
            k = int(i)
        except (TypeError, ValueError):
            k = 0
        # an id outside 1..n maps to 0, which no chunk has: the audit rejects it
        ids.append(chunks[k - 1].chunk_id if 1 <= k <= len(chunks) else 0)
    return {**risk, "chunk_ids": ids}


def _extract_part(
    llm: LlmClient, info: FilingInfo, chunks: list[ChunkIn], label: str, out: Extraction, depth: int
) -> None:
    user = {"role": "user", "content": build_message(info, chunks, part=label)}
    messages: list[dict[str, Any]] = [user]
    for attempt in range(2):
        r = llm.complete(
            TASK, messages=messages, accession_no=info.accession_no,
            output_schema=RISK_EXTRACTION_SCHEMA,
        )  # fmt: skip
        out.n_calls += 1
        out.cost_usd += r.cost_usd
        out.prompt_version, out.model = r.prompt_version, r.model
        if r.stop_reason == "max_tokens" and len(chunks) > 1 and depth < MAX_SPLITS:
            mid = len(chunks) // 2
            log.info("%s: reply cut off, splitting %d chunks", info.accession_no, len(chunks))
            _extract_part(llm, info, chunks[:mid], f"{label} (first half)", out, depth + 1)
            _extract_part(llm, info, chunks[mid:], f"{label} (second half)", out, depth + 1)
            return
        if r.stop_reason != "end_turn":
            out.failed = f"stop_reason {r.stop_reason}"
            return
        risks, errors = parse_reply(r.text, len(chunks))
        if errors and attempt == 0:
            log.info("%s%s: retrying, %d problem(s): %s", info.accession_no, label,
                     len(errors), "; ".join(errors[:3]))  # fmt: skip
        if not errors or attempt == 1:
            if not risks and errors:
                out.failed = errors[0]
                return
            out.risks += [_to_db_ids(x, chunks) for x in risks if isinstance(x, dict)]
            out.errors += errors
            return
        messages = [
            user,
            {"role": "assistant", "content": r.text},
            {
                "role": "user",
                "content": "Your reply failed these checks:\n- "
                + "\n- ".join(errors[:30])
                + "\nReturn the complete list again, fixing every problem.",
            },
        ]


def _part_label(n: int, total: int) -> str:
    return f", part {n} of {total}" if total > 1 else ""


def first_requests(
    llm: LlmClient, info: FilingInfo, chunks: Sequence[ChunkIn], *, max_chars: int
) -> list[PreparedRequest]:
    """The first request for each part of a filing, exactly as extract_filing sends it: what a
    backfill submits as a Message Batch (follow-ups such as retries are sent live)."""
    parts = split_parts(chunks, max_chars)
    return [
        llm.prepare(
            TASK,
            messages=[
                {
                    "role": "user",
                    "content": build_message(info, part, part=_part_label(n, len(parts))),
                }
            ],
            output_schema=RISK_EXTRACTION_SCHEMA,
            accession_no=info.accession_no,
        )
        for n, part in enumerate(parts, start=1)
    ]


def extract_filing(
    llm: LlmClient, info: FilingInfo, chunks: Sequence[ChunkIn], *, max_chars: int
) -> Extraction:
    out = Extraction()
    parts = split_parts(chunks, max_chars)
    for n, part in enumerate(parts, start=1):
        _extract_part(llm, info, part, _part_label(n, len(parts)), out, depth=0)
        if out.failed:
            return out
    # parts (and halves) overlap at their edges: keep the first copy of each title
    seen: set[str] = set()
    unique = []
    for risk in out.risks:
        key = _norm_title(risk.get("title", ""))
        if key and key in seen:
            continue
        seen.add(key)
        unique.append(risk)
    out.risks = unique
    return out


# ----------------------------------------------------------------------------- pipeline step
_PENDING_SQL = """
SELECT m.accession_no, m.cik, m.form, c.ticker, c.name,
       (SELECT s.fiscal_year FROM audit.filing_sections s
         WHERE s.accession_no = m.accession_no LIMIT 1) AS fiscal_year
FROM bronze.filing_manifest m
JOIN silver.companies c ON c.cik = m.cik
LEFT JOIN audit.risk_extractions x ON x.accession_no = m.accession_no
WHERE m.status = 'staged' AND x.accession_no IS NULL AND m.form = ANY(%s)
ORDER BY m.filed_at
"""
_CHUNKS_SQL = """
SELECT chunk_id, text FROM audit.chunks WHERE accession_no = %s AND item = '1A' ORDER BY ordinal
"""
_INSERT_RISK = """
INSERT INTO audit.risk_factors (accession_no, cik, fiscal_year, ordinal, title, category,
    summary, chunk_ids, prompt_version, model)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_UPSERT_EXTRACTION = """
INSERT INTO audit.risk_extractions (accession_no, status, error, n_risks, n_calls, cost_usd,
    prompt_version, model, extracted_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
ON CONFLICT (accession_no) DO UPDATE SET status = EXCLUDED.status, error = EXCLUDED.error,
    n_risks = EXCLUDED.n_risks, n_calls = EXCLUDED.n_calls, cost_usd = EXCLUDED.cost_usd,
    prompt_version = EXCLUDED.prompt_version, model = EXCLUDED.model, extracted_at = now()
"""


def _str(v: Any) -> str | None:
    return None if v is None else str(v)


def save_extraction(conn: psycopg.Connection, info: FilingInfo, ex: Extraction) -> None:
    status = "failed" if ex.failed else "ok"
    error = ex.failed or ("; ".join(ex.errors[:20]) if ex.errors else None)
    with conn.transaction():
        conn.execute("DELETE FROM audit.risk_factors WHERE accession_no = %s", (info.accession_no,))
        for n, r in enumerate(ex.risks, start=1):
            conn.execute(
                _INSERT_RISK,
                (
                    info.accession_no, info.cik, info.fiscal_year, n, _str(r.get("title")),
                    _str(r.get("category")), _str(r.get("summary")), list(r["chunk_ids"]),
                    ex.prompt_version, ex.model,
                ),
            )  # fmt: skip
        conn.execute(
            _UPSERT_EXTRACTION,
            (
                info.accession_no, status, error, len(ex.risks), ex.n_calls, ex.cost_usd,
                ex.prompt_version, ex.model,
            ),
        )  # fmt: skip


def pending_filings(
    conn: psycopg.Connection, only: Sequence[str] | None = None
) -> list[tuple[FilingInfo, list[ChunkIn]]]:
    """Staged filings of the extracted forms (10-K) that have no extraction yet, with their
    Item 1A chunks."""
    forms = pipeline_config().get("extract_risk_forms", ["10-K"])
    rows = conn.execute(_PENDING_SQL, (forms,)).fetchall()
    if only is not None:
        rows = [r for r in rows if r["accession_no"] in set(only)]
    out = []
    for row in rows:
        info = FilingInfo(
            row["accession_no"], row["cik"], row["ticker"], row["name"], row["form"],
            row["fiscal_year"],
        )  # fmt: skip
        chunks = [
            ChunkIn(r["chunk_id"], r["text"])
            for r in conn.execute(_CHUNKS_SQL, (info.accession_no,))
        ]
        out.append((info, chunks))
    return out


def batch_requests(
    conn: psycopg.Connection, llm: LlmClient, *, max_chars: int = DEFAULT_MAX_CHARS
) -> list[PreparedRequest]:
    """First requests of every pending extraction, for a Message Batch."""
    return [
        req
        for info, chunks in pending_filings(conn)
        if chunks
        for req in first_requests(llm, info, chunks, max_chars=max_chars)
    ]


def extract_risks(
    conn: psycopg.Connection,
    llm: LlmClient,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    only: Sequence[str] | None = None,
) -> StepResult:
    """Extract risk factors for every staged filing that has no extraction yet. A filing with
    no Item 1A chunks gets a failed extraction (the audit then reports the missing section).
    Stops at the monthly budget; filings not reached stay staged for the next run."""
    pending = pending_filings(conn, only)
    result = StepResult(rows_in=len(pending))
    cost = Decimal(0)
    for info, chunks in pending:
        if not chunks:
            save_extraction(conn, info, Extraction(failed="no Item 1A chunks to extract from"))
            result.rows_rejected += 1
            continue
        try:
            ex = extract_filing(llm, info, chunks, max_chars=max_chars)
        except BudgetExceededError as e:
            result.detail["stopped"] = f"budget: {e}"
            log.warning("risk extraction stopped: %s", e)
            break
        except Exception as e:  # an API error: leave the filing staged, retry next run
            result.rows_rejected += 1
            result.detail.setdefault("errors", {})[info.accession_no] = type(e).__name__
            log.exception("risk extraction failed for %s", info.accession_no)
            continue
        save_extraction(conn, info, ex)
        cost += ex.cost_usd
        if ex.failed:
            result.rows_rejected += 1
            result.detail.setdefault("failed", {})[info.accession_no] = ex.failed
        else:
            result.rows_out += 1
            result.detail.setdefault("risks", {})[info.accession_no] = len(ex.risks)
        log.info(
            "%s %s FY%s: %d risks, %d call(s), $%.4f%s", info.ticker, info.accession_no,
            info.fiscal_year, len(ex.risks), ex.n_calls, ex.cost_usd,
            f" ({len(ex.errors)} problems)" if ex.errors else "",
        )  # fmt: skip
    result.detail["cost_usd"] = float(cost)
    return result
