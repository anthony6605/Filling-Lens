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


class AskResponse(BaseModel):
    answer_id: str
    question: str
    answer: str
    route: str
    verified: bool
    guard_errors: list[str]
    companies: list[str]
    fiscal_years: list[int]
    citations: list[CitationOut]
    cost_usd: float
    latency_ms: int
    llm_calls: int


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    """Answer a question about the filings, citing the chunks it used ([c:123])."""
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
