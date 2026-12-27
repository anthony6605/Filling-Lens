from contextlib import contextmanager

import app.api as api
from fastapi.testclient import TestClient


def test_health_ok(monkeypatch):
    class FakeConn:
        def execute(self, *_):
            class R:
                def fetchone(self):
                    return {"n": 1}

            return R()

    @contextmanager
    def fake_connect():
        yield FakeConn()

    monkeypatch.setattr(api, "connect", fake_connect)
    r = TestClient(api.app).get("/health")
    assert r.status_code == 200
    assert r.json()["db"] == {"ok": True, "migrations": 1}


def test_health_reports_db_down(monkeypatch):
    @contextmanager
    def broken_connect():
        raise ConnectionError("no db")
        yield

    monkeypatch.setattr(api, "connect", broken_connect)
    r = TestClient(api.app).get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded"


# ----------------------------------------------------------------------------- phase 4 endpoints
import pytest  # noqa: E402

COMPANY = {"ticker": "MSFT", "name": "MICROSOFT CORP", "cik": "0000789019",
           "fiscal_year_end": "0630"}  # fmt: skip


@pytest.fixture
def client(monkeypatch):
    @contextmanager
    def fake_connect(*_, **__):
        yield object()

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api.queries, "company",
                        lambda _c, t: COMPANY if t.upper() == "MSFT" else None)  # fmt: skip
    return TestClient(api.app)


def test_unknown_ticker_is_404(client):
    for path in ("/companies/ZZZ/financials", "/companies/ZZZ/risks"):
        r = client.get(path)
        assert r.status_code == 404 and "ZZZ" in r.json()["detail"]


def test_financials_passes_period(client, monkeypatch):
    seen = {}

    def fake(_c, cik, ticker, annual):
        seen.update(cik=cik, ticker=ticker, annual=annual)
        return []

    monkeypatch.setattr(api.queries, "financials", fake)
    r = client.get("/companies/msft/financials?period=quarterly")
    assert r.status_code == 200 and r.json()["period"] == "quarterly"
    assert seen == {"cik": "0000789019", "ticker": "MSFT", "annual": False}
    assert client.get("/companies/MSFT/financials?period=weekly").status_code == 422


def test_risks_for_missing_year_lists_available_years(client, monkeypatch):
    monkeypatch.setattr(api.queries, "risks", lambda *_: {
        "fiscal_year": 2019, "available_fiscal_years": [2026, 2025], "risks": None})  # fmt: skip
    r = client.get("/companies/MSFT/risks?fiscal_year=2019")
    assert r.status_code == 404 and "[2026, 2025]" in r.json()["detail"]


def test_filing_changes_404(client, monkeypatch):
    monkeypatch.setattr(api.queries, "filing_changes", lambda *_: None)
    assert client.get("/filings/nope/changes").status_code == 404


def test_feedback(client, monkeypatch):
    saved = []

    def fake_save(_c, answer_id, rating, comment):
        saved.append((str(answer_id), rating, comment))
        return 7 if str(answer_id).endswith("1") else None

    monkeypatch.setattr(api.queries, "save_feedback", fake_save)
    ok = "00000000-0000-0000-0000-000000000001"
    r = client.post("/feedback", json={"answer_id": ok, "rating": -1, "comment": "wrong year"})
    assert r.status_code == 201 and r.json() == {"feedback_id": 7, "answer_id": ok, "rating": -1}
    assert saved == [(ok, -1, "wrong year")]
    unknown = "00000000-0000-0000-0000-000000000002"
    assert client.post("/feedback", json={"answer_id": unknown, "rating": 1}).status_code == 404
    assert client.post("/feedback", json={"answer_id": ok, "rating": 0}).status_code == 422
    assert client.post("/feedback", json={"answer_id": "x", "rating": 1}).status_code == 422


def test_list_limits_are_bounded(client, monkeypatch):
    monkeypatch.setattr(api.queries, "recent_changes", lambda *_: [])
    monkeypatch.setattr(api.queries, "list_alerts", lambda *_: [])
    assert client.get("/changes?limit=10").json() == []
    assert client.get("/alerts?ticker=MSFT").json() == []
    assert client.get("/changes?limit=0").status_code == 422
    assert client.get("/alerts?limit=1000").status_code == 422
