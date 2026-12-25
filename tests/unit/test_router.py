"""Router: structured-output schema, parsing, fallbacks. The LLM is a stub."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from filinglens.copilot import router
from filinglens.copilot.numbers import METRICS
from filinglens.copilot.scope import Company
from filinglens.llm.budget import BudgetExceededError
from tests.fakes import route_reply

COMPANIES = {
    "MSFT": Company("MSFT", "MICROSOFT CORP", ("0000789019",)),
    "AAPL": Company("AAPL", "Apple Inc.", ("0000320193",)),
    "XOM": Company("XOM", "Exxon Mobil Corp", ("0002115436", "0000034088")),
}


class StubLlm:
    def __init__(self, reply=None, *, stop_reason="end_turn", error=None):
        self.reply, self.stop_reason, self.error = reply, stop_reason, error
        self.calls = []

    def complete(self, task, **kw):
        self.calls.append((task, kw))
        if self.error:
            raise self.error
        return SimpleNamespace(text=self.reply, stop_reason=self.stop_reason,
                               cost_usd=Decimal("0.0002"))  # fmt: skip


@pytest.fixture(autouse=True)
def _companies(monkeypatch):
    monkeypatch.setattr(router, "load_companies", lambda conn: COMPANIES)


def test_schema_follows_structured_output_rules():
    s = router.route_schema(sorted(COMPANIES))
    assert s["additionalProperties"] is False
    assert set(s["required"]) == set(s["properties"])
    assert s["properties"]["tickers"]["items"]["enum"] == ["AAPL", "MSFT", "XOM"]
    assert s["properties"]["metrics"]["items"]["enum"] == list(METRICS)
    text = json.dumps(s)
    for unsupported in ("maxItems", "minimum", "maximum", "oneOf", '"not"', "nullable"):
        assert unsupported not in text


def test_routes_numbers_and_text_question():
    llm = StubLlm(route_reply("both", ["MSFT"], metrics=["operating_margin"], last_n_years=3))
    plan = router.route_question(None, llm, "Microsoft margin over 3 years and why?")
    assert plan.route == "both" and plan.source == "llm"
    assert [c.ticker for c in plan.companies] == ["MSFT"]
    assert plan.metrics == ["operating_margin"] and plan.last_n_years == 3
    task, kw = llm.calls[0]
    assert task == "route" and kw["output_schema"]["type"] == "object"
    assert (
        "<question>Microsoft margin over 3 years and why?</question>"
        in (kw["messages"][0]["content"])
    )


def test_numbers_route_without_metrics_becomes_text():
    plan = router.route_question(None, StubLlm(route_reply("numbers", ["AAPL"])), "Apple?")
    assert plan.route == "text"


def test_out_of_scope_is_kept():
    plan = router.route_question(None, StubLlm(route_reply("out_of_scope", ["AAPL"])), "Buy?")
    assert plan.route == "out_of_scope"


def test_rule_based_finder_fills_in_missing_companies():
    plan = router.route_question(None, StubLlm(route_reply("text", [])), "What does AAPL say?")
    assert [c.ticker for c in plan.companies] == ["AAPL"]


@pytest.mark.parametrize(
    "llm",
    [
        StubLlm(error=RuntimeError("api down")),
        StubLlm("not json"),
        StubLlm(route_reply("text", ["AAPL"]), stop_reason="refusal"),
        StubLlm(route_reply("text", ["AAPL"]), stop_reason="max_tokens"),
    ],
)
def test_router_failure_falls_back_to_rules_and_text(llm):
    plan = router.route_question(None, llm, "Apple supply chain risks in FY2025")
    assert plan.source == "fallback" and plan.route == "text"
    assert [c.ticker for c in plan.companies] == ["AAPL"] and plan.fiscal_years == [2025]


def test_budget_refusal_is_not_swallowed():
    with pytest.raises(BudgetExceededError):
        router.route_question(None, StubLlm(error=BudgetExceededError("over")), "Apple?")


def test_request_parameters_override_detection():
    llm = StubLlm(route_reply("numbers", ["AAPL"], metrics=["revenue"], fiscal_years=[2024]))
    plan = router.route_question(None, llm, "revenue?", tickers=["xom"], fiscal_years=[2025])
    assert [c.ticker for c in plan.companies] == ["XOM"] and plan.fiscal_years == [2025]
    with pytest.raises(KeyError):
        router.route_question(None, llm, "revenue?", tickers=["NOPE"])


def test_schema_has_forms_quarters_and_what_changed():
    props = router.route_schema(sorted(COMPANIES))["properties"]
    assert props["forms"]["items"]["enum"] == ["10-K", "10-Q"]
    assert props["fiscal_quarters"]["items"]["enum"] == ["Q1", "Q2", "Q3"]
    assert props["what_changed"]["type"] == "boolean"


def test_quarter_question_searches_10qs():
    llm = StubLlm(route_reply("text", ["MSFT"], fiscal_quarters=["Q1"], fiscal_years=[2027]))
    plan = router.route_question(None, llm, "What did Microsoft say in Q1 FY2027?")
    assert plan.forms == ["10-Q"] and plan.quarters == ["Q1"] and plan.fiscal_years == [2027]


def test_latest_quarter_and_what_changed_are_parsed():
    llm = StubLlm(route_reply("text", ["AAPL"], forms=["10-Q"]))
    plan = router.route_question(None, llm, "What did Apple say last quarter?")
    assert plan.forms == ["10-Q"] and plan.quarters == [] and not plan.what_changed
    llm = StubLlm(route_reply("numbers", ["AAPL"], metrics=["new_risk_count"], what_changed=True))
    plan = router.route_question(None, llm, "What new risks did Apple add?")
    assert plan.what_changed and plan.route == "numbers" and plan.metrics == ["new_risk_count"]


def test_v1_reply_without_new_fields_still_parses():
    reply = json.loads(route_reply("text", ["AAPL"]))
    for k in ("forms", "fiscal_quarters", "what_changed"):
        reply.pop(k)
    plan = router.route_question(None, StubLlm(json.dumps(reply)), "Apple?")
    assert plan.source == "llm" and plan.forms == [] and not plan.what_changed
