"""The Streamlit dashboard, run headless (streamlit.testing) against recorded real API
responses (tests/fixtures/api, recorded from the dev database: AAPL and JPM)."""

import gzip
import json
from pathlib import Path
from typing import ClassVar

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import filinglens.product.ui as ui

FIX = Path(__file__).parents[1] / "fixtures" / "api" / "responses.json.gz"
LINEAGE = Path(__file__).parents[1] / "fixtures" / "api" / "lineage.json"  # live stack, phase 6
DASHBOARD = str(Path(__file__).parents[2] / "app" / "dashboard.py")
ANSWER_ID = "5f0c1d1e-0000-4000-8000-000000000001"
ASK_RESPONSE = {
    "answer_id": ANSWER_ID,
    "question": "What does Apple say about supply-chain risk?",
    "answer": "Apple relies on outsourcing partners in Asia [c:10469]. Revenue was $478.8B "
    "[f:AAPL:revenue:FY2026].",
    "route": "both",
    "verified": True,
    "guard_errors": [],
    "companies": ["AAPL"],
    "fiscal_years": [2026],
    "metrics": ["revenue"],
    "citations": [
        {"ref": "c:10469", "kind": "chunk", "ticker": "AAPL", "company": "Apple Inc.",
         "fiscal_year": 2026, "sec_url": "https://www.sec.gov/x.htm#risk", "form": "10-K",
         "item": "1A", "section_title": "Risk Factors", "snippet": "Outsourcing partners..."},
        {"ref": "f:AAPL:revenue:FY2026", "kind": "fact", "ticker": "AAPL",
         "company": "Apple Inc.", "fiscal_year": 2026, "sec_url": "https://www.sec.gov/idx/"},
    ],
    "numbers": [
        {"ref": "f:AAPL:revenue:FY2026", "ticker": "AAPL", "metric": "revenue",
         "label": "Revenue", "fiscal_year": 2026, "value": 478834000000.0, "unit": "USD",
         "display": "$478.8B", "period": "FY2026", "sec_url": "https://www.sec.gov/idx/"},
    ],
    "route_source": "llm",
    "cost_usd": 0.0154,
    "latency_ms": 6120,
    "llm_calls": 2,
}  # fmt: skip


class FakeApi:
    """Serves the recorded responses; records POSTs."""

    responses = json.loads(gzip.decompress(FIX.read_bytes())) | json.loads(LINEAGE.read_text())
    posts: ClassVar[list] = []

    def __init__(self, *_, **__):
        self.base_url = "http://fake"

    def get(self, path, **params):
        params = {k: v for k, v in params.items() if v is not None}
        query = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        key = f"{path}?{query}" if query else path
        if key not in self.responses:
            raise ui.ApiError(404, f"not recorded: {key}")
        return self.responses[key]

    def post(self, path, body):
        FakeApi.posts.append((path, body))
        if path == "/ask":
            return ASK_RESPONSE
        if path == "/feedback":
            return {"feedback_id": 1, "answer_id": body["answer_id"], "rating": body["rating"]}
        raise ui.ApiError(404, path)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(ui, "Api", FakeApi)
    FakeApi.posts = []
    st.cache_data.clear()
    st.cache_resource.clear()
    at = AppTest.from_file(DASHBOARD, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def labels(at):
    return {m.label: (m.value, m.delta) for m in at.metric}


def test_company_tab_shows_numbers_and_risks(app):
    m = labels(app)
    assert m["Revenue FY2026"] == ("$478.8B", "+15.1%")
    assert m["Gross margin"] == ("48.8%", "+1.9 pp")
    assert m["Risk factors FY2026"] == ("43", "8 new, 2 removed")
    assert "Risk factors" in [s.value for s in app.subheader]
    risk_table = next(df.value for df in app.dataframe if "Risk factor" in df.value.columns)
    assert len(risk_table) == 43
    assert set(risk_table["Change"]) == {"New", "Rewritten", "Unchanged"}

    app.toggle(key="changed-AAPL-2026").set_value(True).run()
    risk_table = next(df.value for df in app.dataframe if "Risk factor" in df.value.columns)
    assert set(risk_table["Change"]) == {"New", "Rewritten"} and len(risk_table) == 17


def test_company_without_gross_margin(app):
    app.selectbox(key="company").set_value("JPM").run()
    assert not app.exception
    m = labels(app)
    assert m["Gross margin"][0] == "n/a"
    assert any("no gross margin" in c.value for c in app.caption)


def test_unrecorded_company_shows_an_error_not_a_crash(app):
    app.selectbox(key="company").set_value("MSFT").run()
    assert not app.exception
    assert any("not recorded" in e.value for e in app.error)


def test_what_changed_tab_links_every_citation(app):
    assert app.selectbox(key="chg-pick").value == "0000320193-26-000026"  # AAPL FY2026
    report = next(m.value for m in app.markdown if "Overview" in m.value)
    assert "\\[[r:3](https://www.sec.gov/" in report
    assert "#### Risk factors" in report  # report headings made smaller
    assert labels(app)["New risks"][0] == "8"
    app.toggle(key="chg-latest").set_value(False).run()
    assert len(app.selectbox(key="chg-pick").options) == 20
    app.selectbox(key="chg-pick").set_value("0000320193-25-000079").run()  # no report
    assert not app.exception
    assert any("No report for this filing" in i.value for i in app.info)


def test_ask_tab_answer_and_feedback(app):
    app.text_area[0].input("What does Apple say about supply-chain risk?")
    app.button[0].click().run()
    assert ("/ask", {"question": "What does Apple say about supply-chain risk?",
                     "tickers": None}) in FakeApi.posts  # fmt: skip
    assert any("Verified" in s.value for s in app.success)
    answer = next(m.value for m in app.markdown if "outsourcing" in m.value)
    assert "\\[[c:10469](https://www.sec.gov/x.htm#risk)\\]" in answer
    assert any("$0.0154" in c.value for c in app.caption)

    next(b for b in app.button if b.label == "👍 Helpful").click().run()
    assert FakeApi.posts[-1] == ("/feedback", {"answer_id": ANSWER_ID, "rating": 1, "comment": ""})
    assert any("Thanks for the feedback" in c.value for c in app.caption)


def test_empty_question_is_not_sent(app):
    app.button[0].click().run()
    assert FakeApi.posts == []
    assert any("Type a question" in w.value for w in app.warning)


def test_lineage_tab_draws_the_graph_and_lists_tasks(app):
    assert any("digraph lineage" in g.proto.spec for g in app.get("graphviz_chart"))
    tasks = next(df.value for df in app.dataframe if "Task" in df.value.columns)
    assert set(tasks["Task"]) == {
        "alerts.send", "dbt_wap.build_audit_publish", "filinglens_healthcheck.check"
    }  # fmt: skip
    assert set(tasks["Latest run"]) == {"succeeded"}
    dbt = tasks[tasks["Task"] == "dbt_wap.build_audit_publish"].iloc[0]
    assert (dbt["Reads"], dbt["Writes"]) == (10, 9)


def test_lineage_tab_narrows_to_one_dataset(app):
    mart = "postgres://postgres:5432/filinglens.gold.mart_filing_changes"
    app.selectbox(key="lineage-dataset").set_value(mart).run()
    assert not app.exception
    tasks = next(df.value for df in app.dataframe if "Task" in df.value.columns)
    assert set(tasks["Task"]) == {"alerts.send", "dbt_wap.build_audit_publish"}
    spec = next(g.proto.spec for g in app.get("graphviz_chart"))
    assert "penwidth=2.5" in spec  # the picked dataset is highlighted
