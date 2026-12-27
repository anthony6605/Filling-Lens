"""Route a question: numbers, text, both, or out of scope; which companies, years, metrics.

claude-haiku-5-5 answers with structured output (a JSON schema), so the reply always parses
and can only name known tickers, metrics and 10-K items. It also says which forms to search
(10-K, 10-Q), which fiscal quarters, and whether the question asks what changed versus the
previous 10-K. If the call fails for any reason
(API error, refusal, budget), the router falls back to the rule-based scope from phase 1 and
the text route, so a question still gets an answer.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal

import psycopg

from filinglens.copilot.numbers import METRIC_DEFINITIONS, METRICS, QUARTERS
from filinglens.copilot.scope import Company, find_companies, find_years, load_companies
from filinglens.llm.budget import BudgetExceededError
from filinglens.llm.client import LlmClient

log = logging.getLogger(__name__)

ROUTES = ("numbers", "text", "both", "out_of_scope")
ITEMS = ("1", "1A", "1B", "1C", "2", "3", "5", "7", "7A", "8", "9A")
FORMS = ("10-K", "10-Q")


@dataclass
class RoutePlan:
    route: str
    companies: list[Company]
    fiscal_years: list[int] = field(default_factory=list)
    last_n_years: int | None = None
    metrics: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)
    forms: list[str] = field(default_factory=list)  # empty -> 10-K
    quarters: list[str] = field(default_factory=list)  # Q1-Q3
    what_changed: bool = False
    source: str = "llm"  # llm | fallback | request
    cost_usd: Decimal = Decimal(0)
    llm_calls: int = 0


def route_schema(tickers: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "route": {"type": "string", "enum": list(ROUTES)},
            "tickers": {"type": "array", "items": {"type": "string", "enum": tickers}},
            "fiscal_years": {"type": "array", "items": {"type": "integer"}},
            "last_n_years": {"type": ["integer", "null"]},
            "metrics": {"type": "array", "items": {"type": "string", "enum": list(METRICS)}},
            "items": {"type": "array", "items": {"type": "string", "enum": list(ITEMS)}},
            "forms": {"type": "array", "items": {"type": "string", "enum": list(FORMS)}},
            "fiscal_quarters": {
                "type": "array",
                "items": {"type": "string", "enum": list(QUARTERS)},
            },
            "what_changed": {"type": "boolean"},
        },
        "required": [
            "route",
            "tickers",
            "fiscal_years",
            "last_n_years",
            "metrics",
            "items",
            "forms",
            "fiscal_quarters",
            "what_changed",
        ],
        "additionalProperties": False,
    }


def _companies_block(companies: dict[str, Company]) -> str:
    return "\n".join(f"- {t}: {c.name}" for t, c in sorted(companies.items()))


def _metrics_block() -> str:
    return "\n".join(f"- {name}: {METRIC_DEFINITIONS[name]}" for name in METRICS)


def _fallback(question: str, companies: dict[str, Company]) -> RoutePlan:
    found = find_companies(question, companies)
    return RoutePlan(
        route="text",
        companies=[companies[t] for t in found],
        fiscal_years=find_years(question),
        source="fallback",
    )


def route_question(
    conn: psycopg.Connection,
    llm: LlmClient,
    question: str,
    *,
    tickers: list[str] | None = None,
    fiscal_years: list[int] | None = None,
) -> RoutePlan:
    companies = load_companies(conn)
    if tickers:
        unknown = [t for t in tickers if t.upper() not in companies]
        if unknown:
            raise KeyError(f"Unknown ticker(s): {unknown}")
    user = (
        f"<companies>\n{_companies_block(companies)}\n</companies>\n"
        f"<metrics>\n{_metrics_block()}\n</metrics>\n\n"
        f"<question>{question}</question>"
    )
    plan: RoutePlan
    try:
        r = llm.complete(
            "route",
            messages=[{"role": "user", "content": user}],
            output_schema=route_schema(sorted(companies)),
        )
        if r.stop_reason != "end_turn":
            raise ValueError(f"router stopped with {r.stop_reason}")
        data = json.loads(r.text)
        plan = RoutePlan(
            route=data["route"],
            companies=[companies[t] for t in dict.fromkeys(data["tickers"]) if t in companies],
            fiscal_years=sorted({y for y in data["fiscal_years"] if 1990 <= y <= 2100}),
            last_n_years=data["last_n_years"] if (data["last_n_years"] or 0) > 0 else None,
            metrics=[m for m in dict.fromkeys(data["metrics"]) if m in METRICS],
            items=[i for i in dict.fromkeys(data["items"]) if i in ITEMS],
            forms=[f for f in dict.fromkeys(data.get("forms") or []) if f in FORMS],
            quarters=[q for q in dict.fromkeys(data.get("fiscal_quarters") or []) if q in QUARTERS],
            what_changed=bool(data.get("what_changed")),
            cost_usd=r.cost_usd,
            llm_calls=1,
        )
        if plan.quarters and "10-Q" not in plan.forms:
            plan.forms.append("10-Q")  # a fiscal quarter is only in a 10-Q
        if plan.route in ("numbers", "both") and not plan.metrics:
            plan.route = "text"  # nothing to look up: answer from the filing text
        if not plan.companies and plan.route != "out_of_scope":
            # the rule-based finder as a second opinion (e.g. a ticker typed in lower case)
            plan.companies = [companies[t] for t in find_companies(question, companies)]
    except BudgetExceededError:
        raise
    except Exception as e:  # router failure must not fail the question
        log.warning("router failed (%s); using the rule-based scope", type(e).__name__)
        plan = _fallback(question, companies)
    if tickers:  # explicit request parameters win over detection
        plan.companies = [companies[t.upper()] for t in tickers]
        plan.source = "request" if plan.source == "llm" else plan.source
    if fiscal_years:
        plan.fiscal_years = sorted(set(fiscal_years))
    return plan
