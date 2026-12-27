"""Message Batches for backfills: many requests at half price, results into the LLM cache.

A backfill builds the first request of every pending filing (`PreparedRequest`, the exact
request `LlmClient.complete` would send) and calls `run_batch`. It:

1. drops requests already in ops.llm_cache, and duplicates,
2. checks the monthly budget against the worst-case cost of all of them at the batch price,
3. submits them (at most `chunk_size` per batch) and records each batch in ops.llm_batches
   before waiting, so an interrupted run can be collected later,
4. polls until each batch has ended, then logs every result to ops.llm_calls at the batch
   price and writes each successful reply to ops.llm_cache.

The ordinary pipeline step then runs as usual and gets those replies from the cache. Requests
that errored or expired, and follow-up calls (a retry after a failed check, a split after a
cut-off reply), go to the API live at the normal price.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import psycopg

from filinglens.db.connection import connect
from filinglens.llm.budget import check_budget, month_to_date_spend, worst_case_cost
from filinglens.llm.client import LlmClient, PreparedRequest
from filinglens.llm.pricing import Usage, request_cost

log = logging.getLogger(__name__)

MAX_REQUESTS_PER_BATCH = 10_000  # the API allows 100,000 (and 256 MB); smaller is easier to retry


@dataclass
class BatchPlan:
    """What a batch run would send, before anything is sent."""

    to_send: list[PreparedRequest]
    cached: int
    duplicates: int
    worst_case_usd: Decimal  # every prompt uncached and every reply at max_tokens

    @property
    def n(self) -> int:
        return len(self.to_send)


@dataclass
class BatchOutcome:
    batch_ids: list[str] = field(default_factory=list)
    submitted: int = 0
    cached: int = 0
    succeeded: int = 0
    failed: int = 0
    cost_usd: Decimal = Decimal(0)
    errors: dict[str, int] = field(default_factory=dict)  # result type / stop reason -> count

    def add(self, other: BatchOutcome) -> None:
        self.batch_ids += other.batch_ids
        self.succeeded += other.succeeded
        self.failed += other.failed
        self.cost_usd += other.cost_usd
        for k, v in other.errors.items():
            self.errors[k] = self.errors.get(k, 0) + v


def plan_batch(llm: LlmClient, requests: Sequence[PreparedRequest]) -> BatchPlan:
    unique: dict[str, PreparedRequest] = {}
    for r in requests:
        unique.setdefault(r.req_hash, r)
    with connect(llm.database_url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT request_hash FROM ops.llm_cache WHERE request_hash = ANY(%s)",
            (list(unique),),
        ).fetchall()
    hit = {r["request_hash"] for r in rows}
    to_send = [r for h, r in unique.items() if h not in hit]
    worst = sum(
        (
            worst_case_cost(
                llm.config, r.model, prompt_tokens=r.prompt_tokens_estimate,
                max_output_tokens=r.max_tokens, batch=True,
            )
            for r in to_send
        ),
        Decimal(0),
    )  # fmt: skip
    return BatchPlan(to_send, len(hit), len(requests) - len(unique), worst)


def _record_batch(conn: psycopg.Connection, batch_id: str, task: str, n: int) -> None:
    conn.execute(
        "INSERT INTO ops.llm_batches (batch_id, task, n_requests) VALUES (%s, %s, %s)"
        " ON CONFLICT (batch_id) DO NOTHING",
        (batch_id, task, n),
    )


def submit(llm: LlmClient, requests: Sequence[PreparedRequest]) -> str:
    """Send one batch. custom_id is the request's cache key (64 hex characters)."""
    batch = llm.sdk.messages.batches.create(
        requests=[{"custom_id": r.req_hash, "params": r.params} for r in requests]
    )
    tasks = sorted({r.task for r in requests})
    with connect(llm.database_url, autocommit=True) as conn, conn.transaction():
        _record_batch(conn, batch.id, ",".join(tasks), len(requests))
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ops.llm_batch_requests (batch_id, request_hash, task,"
                " prompt_version, model, accession_no) VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                [(batch.id, r.req_hash, r.task, r.prompt_version, r.model, r.accession_no)
                 for r in requests],
            )  # fmt: skip
    log.info("submitted batch %s: %d requests (%s)", batch.id, len(requests), ", ".join(tasks))
    return batch.id


@dataclass(frozen=True)
class _Known:
    """What collect needs to know about a request: from memory, or from ops.llm_batch_requests."""

    task: str
    prompt_version: str
    model: str
    accession_no: str | None
    req_hash: str


def wait(
    llm: LlmClient,
    batch_id: str,
    *,
    poll_seconds: float = 60,
    max_wait_seconds: float = 24 * 3600,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    waited = 0.0
    while True:
        batch = llm.sdk.messages.batches.retrieve(batch_id)
        if batch.processing_status == "ended":
            return batch
        if waited >= max_wait_seconds:
            raise TimeoutError(f"batch {batch_id} still {batch.processing_status}")
        c = batch.request_counts
        log.info("batch %s: %s, %d processing, %d succeeded", batch_id,
                 batch.processing_status, c.processing, c.succeeded)  # fmt: skip
        sleep(poll_seconds)
        waited += poll_seconds


def collect(
    llm: LlmClient, batch_id: str, requests: dict[str, PreparedRequest] | None = None
) -> BatchOutcome:
    """Log and cache the results of an ended batch. Without `requests` (collecting after a
    restart) each result is matched to its request through ops.llm_batch_requests."""
    out = BatchOutcome(batch_ids=[batch_id])
    with connect(llm.database_url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT request_hash, task, prompt_version, model, accession_no"
            " FROM ops.llm_batch_requests WHERE batch_id = %s",
            (batch_id,),
        ).fetchall()
    known = {
        r["request_hash"]: _Known(
            r["task"], r["prompt_version"], r["model"], r["accession_no"], r["request_hash"]
        )
        for r in rows
    } | {
        h: _Known(r.task, r.prompt_version, r.model, r.accession_no, h)
        for h, r in (requests or {}).items()
    }
    with connect(llm.database_url, autocommit=True) as conn:
        for entry in llm.sdk.messages.batches.results(batch_id):
            req = known.get(entry.custom_id)
            result = entry.result
            if result.type != "succeeded":
                out.failed += 1
                out.errors[result.type] = out.errors.get(result.type, 0) + 1
                if req is not None:
                    err = getattr(getattr(result, "error", None), "error", None)
                    llm._log(
                        conn, task=req.task, model=req.model, prompt_version=req.prompt_version,
                        usage=Usage(), cost=Decimal(0), latency_ms=None,
                        status="error", cache_hit=False, req_hash=req.req_hash,
                        accession_no=req.accession_no, batch_id=batch_id,
                        error=f"batch {result.type}: {getattr(err, 'type', '')}".strip(),
                    )  # fmt: skip
                continue
            msg = result.message
            if req is None:  # not submitted by FilingLens: don't guess what it is
                out.failed += 1
                out.errors["unknown_request"] = out.errors.get("unknown_request", 0) + 1
                continue
            task, version = req.task, req.prompt_version
            usage = LlmClient.usage_of(msg)
            cost = request_cost(llm.config, msg.model, usage, batch=True)
            text, stop = LlmClient.text_of(msg), msg.stop_reason
            status = {"refusal": "refused", "max_tokens": "truncated"}.get(stop, "ok")
            llm._log(
                conn, task=task, model=msg.model, prompt_version=version, usage=usage,
                cost=cost, latency_ms=None, status=status, cache_hit=False,
                req_hash=entry.custom_id, accession_no=req.accession_no, batch_id=batch_id,
            )  # fmt: skip
            out.cost_usd += cost
            if status == "ok":
                out.succeeded += 1
                conn.execute(
                    "INSERT INTO ops.llm_cache (request_hash, task, prompt_version, model,"
                    " response_text, stop_reason) VALUES (%s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (request_hash) DO NOTHING",
                    (entry.custom_id, task, version, msg.model, text, stop),
                )
            else:  # a cut-off reply is not cached: the step will split and retry live
                out.failed += 1
                out.errors[status] = out.errors.get(status, 0) + 1
        conn.execute(
            "UPDATE ops.llm_batches SET status = 'collected', succeeded = %s, failed = %s,"
            " cost_usd = %s, ended_at = coalesce(ended_at, now()), collected_at = now()"
            " WHERE batch_id = %s",
            (out.succeeded, out.failed, out.cost_usd, batch_id),
        )
    return out


def run_batch(
    llm: LlmClient,
    requests: Sequence[PreparedRequest],
    *,
    chunk_size: int = MAX_REQUESTS_PER_BATCH,
    poll_seconds: float = 60,
    max_wait_seconds: float = 24 * 3600,
    sleep: Callable[[float], None] = time.sleep,
) -> BatchOutcome:
    plan = plan_batch(llm, requests)
    out = BatchOutcome(cached=plan.cached, submitted=plan.n)
    if not plan.to_send:
        return out
    with connect(llm.database_url, autocommit=True) as conn:
        check_budget(
            spent=month_to_date_spend(conn), projected=plan.worst_case_usd,
            budget=Decimal(str(llm.settings.llm_monthly_budget_usd)),
        )  # fmt: skip
    for i in range(0, plan.n, chunk_size):
        part = plan.to_send[i : i + chunk_size]
        batch_id = submit(llm, part)
        wait(llm, batch_id, poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds,
             sleep=sleep)  # fmt: skip
        out.add(collect(llm, batch_id, {r.req_hash: r for r in part}))
    log.info("batch run: %d sent, %d cached, %d succeeded, %d failed, $%.4f",
             out.submitted, out.cached, out.succeeded, out.failed, out.cost_usd)  # fmt: skip
    return out
