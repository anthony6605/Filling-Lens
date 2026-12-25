"""FilingLens HTTP API (docs at /docs). Endpoints are added phase by phase (see README)."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from filinglens import __version__
from filinglens.db.connection import connect
from filinglens.llm.budget import BudgetExceededError

log = logging.getLogger(__name__)


@lru_cache
def _embedder():
    from filinglens.embed.embedder import get_embedder

    e = get_embedder()
    e.count_tokens(["warm up"])  # loads the model
    return e


@lru_cache
def _llm():
    from filinglens.llm.client import LlmClient

    return LlmClient()


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Load the embedding model in the background so the first /ask doesn't wait for it.
    threading.Thread(target=_embedder, daemon=True).start()
    yield


app = FastAPI(title="FilingLens", version=__version__, lifespan=lifespan)


@app.get("/health")
def health() -> JSONResponse:
    """Liveness plus a database check. Returns 503 if Postgres is unreachable."""
    try:
        with connect() as conn:
            row = conn.execute("SELECT count(*) AS n FROM ops.schema_migrations").fetchone()
        db = {"ok": True, "migrations": row["n"] if row else 0}
    except Exception as e:  # report, don't crash, on any DB error
        db = {"ok": False, "error": type(e).__name__}
    status = 200 if db["ok"] else 503
    body = {"status": "ok" if db["ok"] else "degraded", "version": __version__, "db": db}
    return JSONResponse(body, status_code=status)


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    tickers: list[str] | None = Field(default=None, description="Override company detection")
    fiscal_years: list[int] | None = Field(default=None, description="Default: latest 10-K")


class CitationOut(BaseModel):
    ref: str = Field(
        description="c:<chunk_id> for filing text, f:<ticker>:<metric>:FY<year> for numbers"
    )
    kind: str = Field(description="chunk or fact")
    ticker: str
    company: str
    fiscal_year: int
    sec_url: str | None
    chunk_id: int | None = None
    form: str | None = None
    item: str | None = None
    section_title: str | None = None
    accession_no: str | None = None
    snippet: str | None = None
    metric: str | None = None
    value: str | None = None
    period: str | None = None


class NumberOut(BaseModel):
    ref: str
    ticker: str
    metric: str
    label: str
    fiscal_year: int
    value: float = Field(description="USD, percent, or percentage points (see unit)")
    unit: str
    display: str
    period: str
    sec_url: str | None


class AskResponse(BaseModel):
    answer_id: str
    question: str
    answer: str
    route: str = Field(description="numbers, text, both, out_of_scope, needs_company or no_data")
    verified: bool = Field(description="True when the answer passed the guard")
    guard_errors: list[str]
    companies: list[str]
    fiscal_years: list[int]
    metrics: list[str]
    citations: list[CitationOut]
    numbers: list[NumberOut] = Field(description="Every fact from SQL given to the model")
    route_source: str = Field(description="llm, fallback (rule-based) or request")
    cost_usd: float
    latency_ms: int
    llm_calls: int


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    """Answer a question about the filings. Numbers come from SQL ([f:...] citations), text
    from the filings ([c:...] citations); an answer that fails the guard has verified=false."""
    from filinglens.copilot.answer import answer_question

    try:
        with connect(autocommit=True) as conn:
            result = answer_question(
                conn,
                _llm(),
                _embedder(),
                req.question,
                tickers=req.tickers,
                fiscal_years=req.fiscal_years,
            )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except BudgetExceededError as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    return AskResponse(**result.to_dict())
