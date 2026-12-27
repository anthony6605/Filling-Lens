"""FilingLens HTTP API (docs at /docs).

GET /health, GET /companies, GET /companies/{ticker}/financials,
GET /companies/{ticker}/risks, GET /changes, GET /filings/{accession}/changes, GET /alerts,
GET /lineage, POST /ask, POST /feedback. Everything except /ask reads published data with
fixed SQL (filinglens.product.queries); only /ask calls Claude. POST /api/v1/lineage receives
Airflow's OpenLineage events (it needs LINEAGE_API_KEY; D-054).
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from filinglens import __version__, lineage
from filinglens.config import get_settings
from filinglens.db.connection import connect
from filinglens.llm.budget import BudgetExceededError
from filinglens.product import queries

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


# ----------------------------------------------------------------------------- read endpoints
def _company_or_404(conn, ticker: str) -> dict[str, Any]:
    c = queries.company(conn, ticker)
    if c is None:
        raise HTTPException(status_code=404, detail=f"unknown ticker {ticker.upper()!r}")
    return c


class LatestNumbers(BaseModel):
    fiscal_year: int | None
    period_end: date | None
    revenue: float | None = Field(description="USD")
    net_income: float | None = Field(description="USD")
    gross_margin_pct: float | None
    operating_margin_pct: float | None
    net_margin_pct: float | None
    revenue_growth_yoy_pct: float | None


class RiskSummary(BaseModel):
    fiscal_year: int | None
    risk_count: int | None
    new_risk_count: int | None
    removed_risk_count: int | None


class Latest10K(BaseModel):
    accession_no: str | None
    fiscal_year: int | None
    filed_at: date | None
    has_report: bool


class CompanyOut(BaseModel):
    ticker: str
    name: str
    cik: str
    fiscal_year_end: str | None = Field(description="MMDD")
    latest: LatestNumbers = Field(description="Latest fiscal year with numbers (from XBRL)")
    risks: RiskSummary
    latest_10k: Latest10K = Field(description="Latest 10-K compared with the one before")
    last_filed: dict[str, date | None] = Field(description="Newest filing date per form (live)")
    alerts_30d: int = Field(description="Alerts sent for filings in the last 30 days (live)")
    last_alert: date | None


@app.get("/companies", response_model=list[CompanyOut])
def companies() -> list[dict[str, Any]]:
    """Every loaded company with its latest numbers, risk counts and filing dates."""
    with connect(autocommit=True) as conn:
        return queries.list_companies(conn)


class FinancialPeriod(BaseModel):
    fiscal_year: int
    fiscal_period: str = Field(description="FY, or Q1-Q3 (Q4 is not reported separately)")
    period_start: date | None
    period_end: date | None
    revenue: float | None
    gross_profit: float | None
    gross_profit_is_derived: bool | None
    operating_income: float | None
    net_income: float | None
    gross_margin_pct: float | None
    operating_margin_pct: float | None
    net_margin_pct: float | None
    revenue_growth_yoy_pct: float | None
    net_income_growth_yoy_pct: float | None
    gross_margin_change_pp: float | None
    operating_margin_change_pp: float | None
    net_margin_change_pp: float | None
    sources: dict[str, dict[str, str | None]] = Field(
        description="Per value: XBRL concept and the filing it came from"
    )


class FinancialsOut(BaseModel):
    ticker: str
    name: str
    period: Literal["annual", "quarterly"]
    units: dict[str, str]
    periods: list[FinancialPeriod]


@app.get("/companies/{ticker}/financials", response_model=FinancialsOut)
def company_financials(
    ticker: str, period: Literal["annual", "quarterly"] = "annual"
) -> dict[str, Any]:
    """Reported numbers per fiscal period from gold.fct_financials (XBRL, via dbt)."""
    with connect(autocommit=True) as conn:
        c = _company_or_404(conn, ticker)
        rows = queries.financials(conn, c["cik"], c["ticker"], annual=period == "annual")
    return {
        "ticker": c["ticker"],
        "name": c["name"],
        "period": period,
        "units": {
            "revenue, gross_profit, operating_income, net_income": "USD",
            "*_pct": "percent",
            "*_change_pp": "percentage points versus the prior fiscal year",
        },
        "periods": rows,
    }


class Evidence(BaseModel):
    chunk_id: int
    item: str | None
    section_title: str | None
    sec_url: str


class RiskOut(BaseModel):
    risk_id: int
    title: str
    category: str
    summary: str
    change: str | None = Field(
        description="new, rewritten or unchanged versus the previous 10-K (null if none loaded)"
    )
    prior_title: str | None
    evidence: list[Evidence]


class RemovedRisk(BaseModel):
    risk_id: int
    title: str
    category: str
    summary: str
    fiscal_year: int | None


class RisksOut(BaseModel):
    ticker: str
    fiscal_year: int
    accession_no: str
    filed_at: date
    sec_url: str
    available_fiscal_years: list[int]
    risk_count: int
    by_category: dict[str, int]
    risks: list[RiskOut]
    removed_since_prior: list[RemovedRisk]


@app.get("/companies/{ticker}/risks", response_model=RisksOut)
def company_risks(
    ticker: str, fiscal_year: int | None = Query(default=None, description="Default: latest")
) -> dict[str, Any]:
    """Risk factors extracted from a 10-K's Item 1A, with change status and evidence links."""
    with connect(autocommit=True) as conn:
        c = _company_or_404(conn, ticker)
        out = queries.risks(conn, c["cik"], c["ticker"], fiscal_year)
    if out is None:
        raise HTTPException(status_code=404, detail=f"no risk factors for {c['ticker']}")
    if out["risks"] is None:
        raise HTTPException(
            status_code=404,
            detail=f"no 10-K for fiscal {fiscal_year}; available: {out['available_fiscal_years']}",
        )
    return out


class ChangeSummary(BaseModel):
    accession_no: str
    ticker: str
    company_name: str
    fiscal_year: int
    prior_fiscal_year: int | None
    form: str
    filed_at: date
    sections_changed: int | None
    new_risk_count: int | None
    removed_risk_count: int | None
    rewritten_risk_count: int | None
    number_move_count: int | None
    has_report: bool


@app.get("/changes", response_model=list[ChangeSummary])
def changes(
    ticker: str | None = None, limit: int = Query(default=50, ge=1, le=500)
) -> list[dict[str, Any]]:
    """Filings with a what-changed comparison, newest first."""
    with connect(autocommit=True) as conn:
        return queries.recent_changes(conn, ticker, limit)


class FilingChangesOut(BaseModel):
    accession_no: str
    ticker: str
    company_name: str
    form: str
    fiscal_year: int
    filed_at: date
    sec_url: str | None
    prior_accession_no: str | None
    prior_fiscal_year: int | None
    prior_sec_url: str | None
    sections: dict[str, Any]
    risk_counts: dict[str, int | None]
    risk_changes: dict[str, list[dict[str, Any]]]
    number_moves: list[dict[str, Any]] = Field(description="From SQL, never from the LLM")
    report: str | None = Field(description="Markdown; null unless it passed the guard")
    report_citations: dict[str, dict[str, Any]] = Field(description="ref -> source and SEC link")
    report_published_at: datetime | None
    detector_version: str | None


@app.get("/filings/{accession_no}/changes", response_model=FilingChangesOut)
def filing_changes(accession_no: str) -> dict[str, Any]:
    """What changed in a 10-K versus the company's previous 10-K, with the cited report."""
    with connect(autocommit=True) as conn:
        out = queries.filing_changes(conn, accession_no)
    if out is None:
        raise HTTPException(status_code=404, detail=f"no what-changed data for {accession_no}")
    return out


class AlertOut(BaseModel):
    alert_id: int
    accession_no: str
    ticker: str
    kind: str
    form: str
    items: list[str]
    filed_at: date
    subject: str
    channel: str
    status: str
    created_at: datetime
    sent_at: datetime | None
    sec_url: str


@app.get("/alerts", response_model=list[AlertOut])
def alerts(
    ticker: str | None = None, limit: int = Query(default=50, ge=1, le=500)
) -> list[dict[str, Any]]:
    """Alerts already sent (or printed), newest first."""
    with connect(autocommit=True) as conn:
        return queries.list_alerts(conn, ticker, limit)


class FeedbackRequest(BaseModel):
    answer_id: UUID
    rating: Literal[-1, 1] = Field(description="+1 thumbs up, -1 thumbs down")
    comment: str | None = Field(default=None, max_length=2000)


class FeedbackOut(BaseModel):
    feedback_id: int
    answer_id: UUID
    rating: int


@app.post("/feedback", response_model=FeedbackOut, status_code=201)
def feedback(req: FeedbackRequest) -> dict[str, Any]:
    """Thumbs up/down (and an optional comment) on an /ask answer."""
    with connect(autocommit=True) as conn:
        fid = queries.save_feedback(conn, req.answer_id, req.rating, req.comment)
    if fid is None:
        raise HTTPException(status_code=404, detail=f"unknown answer_id {req.answer_id}")
    return {"feedback_id": fid, "answer_id": req.answer_id, "rating": req.rating}


# ----------------------------------------------------------------------------- lineage (D-054)

MAX_LINEAGE_EVENT_BYTES = 1_000_000
_PRUNE_EVERY_S = 3600.0
_last_prune = 0.0


def _check_lineage_key(request: Request) -> None:
    key = get_settings().lineage_api_key
    if key is None:
        raise HTTPException(status_code=503, detail="LINEAGE_API_KEY is not set on the API")
    auth = request.headers.get("authorization", "")
    scheme, _, given = auth.partition(" ")
    expected = key.get_secret_value().encode()
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.encode(), expected):
        raise HTTPException(status_code=401, detail="missing or wrong lineage API key")


@app.post("/api/v1/lineage", status_code=201)
async def receive_lineage(request: Request) -> dict[str, Any]:
    """OpenLineage HTTP transport endpoint (the path Marquez uses), for Airflow's provider."""
    global _last_prune
    _check_lineage_key(request)
    body = await request.body()
    if len(body) > MAX_LINEAGE_EVENT_BYTES:
        raise HTTPException(status_code=413, detail="event too large")
    try:
        ev = lineage.parse_event(json.loads(body))
    except (ValueError, UnicodeDecodeError) as e:  # json.JSONDecodeError is a ValueError
        raise HTTPException(status_code=400, detail=str(e)) from None
    with connect(autocommit=True) as conn:
        stored = lineage.save_event(conn, ev)
        if time.monotonic() - _last_prune > _PRUNE_EVERY_S:
            _last_prune = time.monotonic()
            deleted = lineage.prune(conn, get_settings().lineage_retention_days)
            if deleted:
                log.info("lineage: pruned %d old events", deleted)
    return {"stored": stored, "job": ev.job_name, "eventType": ev.event_type}


@app.get("/lineage")
def lineage_graph(
    dataset: str | None = Query(default=None, description="only what is upstream/downstream"),
    days: int = Query(default=30, ge=1, le=365),
    format: Literal["json", "dot"] = "json",
) -> Any:
    """Datasets and the tasks that read and write them, from the last `days` of events."""
    with connect(autocommit=True) as conn:
        g = lineage.load_graph(conn, days)
    if dataset is not None:
        if dataset not in g.datasets:
            raise HTTPException(status_code=404, detail=f"no task reads or writes {dataset!r}")
        g = g.around(dataset)
    if format == "dot":
        return JSONResponse({"dot": lineage.to_dot(g, highlight=dataset)})
    return lineage.graph_json(g)
