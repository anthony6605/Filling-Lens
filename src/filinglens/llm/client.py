"""The only place in FilingLens that calls the Claude API.

For every call it:
1. reads the task's model, prompt version, effort and max_tokens from config/llm.yaml,
2. returns a cached response if the exact same request was answered before,
3. checks the monthly budget against the worst-case cost of the call (refuses if over),
4. calls the API, then logs tokens, cost, latency and status to ops.llm_calls.

Backfills can send many requests as one Message Batch at half price (filinglens.llm.batch):
the batch results go into the same cache, so the later ordinary calls are cache hits.

The API key is read from settings as a SecretStr and passed straight to the SDK; it is never
logged. Unit tests inject a fake SDK client: tests never call the API.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from filinglens.config import Settings, get_settings
from filinglens.db.connection import connect
from filinglens.llm.budget import BudgetExceededError, ensure_within_budget
from filinglens.llm.pricing import LlmConfig, Usage, get_llm_config, request_cost

log = logging.getLogger(__name__)
PROMPTS_DIR = Path(__file__).parent / "prompts"
_CHARS_PER_TOKEN_LOW = 3.0  # conservative (English averages ~4): over-estimates the prompt


class LlmError(RuntimeError):
    pass


@dataclass(frozen=True)
class LlmResult:
    text: str
    task: str
    model: str
    prompt_version: str
    stop_reason: str | None
    usage: Usage
    cost_usd: Decimal
    latency_ms: int
    cache_hit: bool
    call_id: int


@dataclass(frozen=True)
class PreparedRequest:
    """A Messages API request built from config/llm.yaml, and its cache key."""

    task: str
    model: str
    prompt_version: str
    max_tokens: int
    system: str
    messages: list[dict[str, Any]]
    params: dict[str, Any]
    req_hash: str
    accession_no: str | None = None

    @property
    def prompt_tokens_estimate(self) -> int:
        return estimate_prompt_tokens(self.system, self.messages)


def load_prompt(version: str) -> str:
    path = PROMPTS_DIR / f"{version}.md"
    return path.read_text().strip()


def estimate_prompt_tokens(system: str, messages: list[dict[str, Any]]) -> int:
    chars = len(system) + len(json.dumps(messages, ensure_ascii=False))
    return int(chars / _CHARS_PER_TOKEN_LOW) + 100


def request_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


class LlmClient:
    def __init__(
        self,
        settings: Settings | None = None,
        config: LlmConfig | None = None,
        *,
        sdk: Any | None = None,
        database_url: str | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.config = config or get_llm_config()
        self.database_url = database_url or self.settings.database_url
        self._sdk = sdk

    @property
    def sdk(self) -> Any:
        if self._sdk is None:
            import anthropic

            key = self.settings.anthropic_api_key
            if key is None:
                raise LlmError("ANTHROPIC_API_KEY is not set")
            self._sdk = anthropic.Anthropic(api_key=key.get_secret_value(), max_retries=2)
        return self._sdk

    # ------------------------------------------------------------------ logging
    def _log(
        self,
        conn: psycopg.Connection,
        *,
        task: str,
        model: str,
        prompt_version: str,
        usage: Usage,
        cost: Decimal,
        latency_ms: int | None,
        status: str,
        cache_hit: bool,
        req_hash: str,
        accession_no: str | None,
        error: str | None = None,
        batch_id: str | None = None,
    ) -> int:
        row = conn.execute(
            """
            INSERT INTO ops.llm_calls (task, model, prompt_version, input_tokens, output_tokens,
                cache_creation_input_tokens, cache_read_input_tokens, cost_usd, latency_ms,
                status, cache_hit, accession_no, request_hash, error, batch_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING call_id
            """,
            (
                task,
                model,
                prompt_version,
                usage.input_tokens,
                usage.output_tokens,
                usage.cache_creation_input_tokens,
                usage.cache_read_input_tokens,
                cost,
                latency_ms,
                status,
                cache_hit,
                accession_no,
                req_hash,
                error,
                batch_id,
            ),
        ).fetchone()
        return row["call_id"] if isinstance(row, dict) else row[0]

    def store_in_cache(
        self, conn: psycopg.Connection, req: PreparedRequest, text: str, stop: str | None
    ) -> None:
        conn.execute(
            "INSERT INTO ops.llm_cache (request_hash, task, prompt_version, model,"
            " response_text, stop_reason) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (request_hash) DO NOTHING",
            (req.req_hash, req.task, req.prompt_version, req.model, text, stop),
        )

    @staticmethod
    def usage_of(resp: Any) -> Usage:
        u = resp.usage
        return Usage(
            input_tokens=u.input_tokens or 0,
            output_tokens=u.output_tokens or 0,
            cache_creation_input_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            cache_read_input_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
        )

    @staticmethod
    def text_of(resp: Any) -> str:
        return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")

    # ------------------------------------------------------------------ requests
    def prepare(
        self,
        task: str,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        output_schema: dict[str, Any] | None = None,
        accession_no: str | None = None,
    ) -> PreparedRequest:
        """Build the request exactly as `complete` sends it (same params, same cache key)."""
        tc = self.config.tasks[task]
        system = system if system is not None else load_prompt(tc.prompt_version)
        params: dict[str, Any] = {
            "model": tc.model,
            "max_tokens": tc.max_tokens,
            "system": system,
            "messages": messages,
        }
        output_config: dict[str, Any] = {}
        if tc.effort:
            output_config["effort"] = tc.effort
        if output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": output_schema}
        if output_config:
            params["output_config"] = output_config
        if tc.thinking == "disabled":
            params["thinking"] = {"type": "disabled"}
        req_hash = request_hash({"task": task, "prompt_version": tc.prompt_version, **params})
        return PreparedRequest(
            task, tc.model, tc.prompt_version, tc.max_tokens, system, messages, params, req_hash,
            accession_no,
        )  # fmt: skip

    # ------------------------------------------------------------------ main entry point
    def complete(
        self,
        task: str,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        accession_no: str | None = None,
        use_cache: bool = True,
        output_schema: dict[str, Any] | None = None,
    ) -> LlmResult:
        """`output_schema` asks for structured output: the reply text is JSON matching it."""
        req = self.prepare(
            task, messages=messages, system=system, output_schema=output_schema,
            accession_no=accession_no,
        )  # fmt: skip
        tc = self.config.tasks[task]
        system, params, req_hash = req.system, req.params, req.req_hash
        zero = Usage()

        with connect(self.database_url, autocommit=True) as conn:
            if use_cache:
                hit = conn.execute(
                    "SELECT response_text, stop_reason FROM ops.llm_cache WHERE request_hash=%s",
                    (req_hash,),
                ).fetchone()
                if hit:
                    call_id = self._log(
                        conn,
                        task=task,
                        model=tc.model,
                        prompt_version=tc.prompt_version,
                        usage=zero,
                        cost=Decimal(0),
                        latency_ms=0,
                        status="cache_hit",
                        cache_hit=True,
                        req_hash=req_hash,
                        accession_no=accession_no,
                    )
                    return LlmResult(
                        hit["response_text"],
                        task,
                        tc.model,
                        tc.prompt_version,
                        hit["stop_reason"],
                        zero,
                        Decimal(0),
                        0,
                        True,
                        call_id,
                    )

            try:
                ensure_within_budget(
                    conn,
                    model=tc.model,
                    prompt_tokens=estimate_prompt_tokens(system, messages),
                    max_output_tokens=tc.max_tokens,
                    budget_usd=self.settings.llm_monthly_budget_usd,
                    config=self.config,
                )
            except BudgetExceededError as e:
                self._log(
                    conn,
                    task=task,
                    model=tc.model,
                    prompt_version=tc.prompt_version,
                    usage=zero,
                    cost=Decimal(0),
                    latency_ms=None,
                    status="refused_budget",
                    cache_hit=False,
                    req_hash=req_hash,
                    accession_no=accession_no,
                    error=str(e),
                )
                raise

            t0 = time.monotonic()
            try:
                resp = self.sdk.messages.create(**params)
            except Exception as e:
                latency = int((time.monotonic() - t0) * 1000)
                self._log(
                    conn,
                    task=task,
                    model=tc.model,
                    prompt_version=tc.prompt_version,
                    usage=zero,
                    cost=Decimal(0),
                    latency_ms=latency,
                    status="error",
                    cache_hit=False,
                    req_hash=req_hash,
                    accession_no=accession_no,
                    error=type(e).__name__,
                )
                raise
            latency = int((time.monotonic() - t0) * 1000)

            usage = self.usage_of(resp)
            cost = request_cost(self.config, tc.model, usage)
            text = self.text_of(resp)
            stop = resp.stop_reason
            status = {"refusal": "refused", "max_tokens": "truncated"}.get(stop, "ok")
            call_id = self._log(
                conn,
                task=task,
                model=tc.model,
                prompt_version=tc.prompt_version,
                usage=usage,
                cost=cost,
                latency_ms=latency,
                status=status,
                cache_hit=False,
                req_hash=req_hash,
                accession_no=accession_no,
            )
            if status == "ok" and use_cache:
                self.store_in_cache(conn, req, text, stop)
            log.info(
                "llm %s %s: %d in / %d out tokens, $%.5f, %d ms, %s",
                task,
                tc.model,
                usage.input_tokens,
                usage.output_tokens,
                cost,
                latency,
                status,
            )
            return LlmResult(
                text, task, tc.model, tc.prompt_version, stop, usage, cost, latency, False, call_id
            )
