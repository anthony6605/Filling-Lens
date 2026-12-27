"""The API's read endpoints and feedback, end to end: seeded silver rows (one 10-K compared
with the year before) plus Microsoft's real XBRL facts -> dbt Write-Audit-Publish ->
gold (including mart_company_snapshot) -> GET endpoints."""

import gzip
import json
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

import app.api as api
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from filinglens.db.connection import connect
from filinglens.db.migrate import migrate
from filinglens.pipeline.xbrl import load_company
from filinglens.transform import dbt_wap

pytestmark = pytest.mark.integration
FIX = Path(__file__).parents[1] / "fixtures"
CIK = "0000789019"
K25, K26, EIGHT_K = "prod-msft-2025", "prod-msft-2026", "prod-msft-8k"
ANSWER = "11111111-2222-4333-8444-555555555555"
RECENT = date.today() - timedelta(days=1)


def _reset_gold(conn):
    # Other test modules publish to gold too; start (and leave) it empty so the max_shrink
    # audit compares only against what this module publishes.
    conn.execute("DROP SCHEMA IF EXISTS gold CASCADE")
    conn.execute("CREATE SCHEMA gold")


def _seed(conn):
    # silver.companies is upserted, never truncated: the ref.company snapshot would record
    # other modules' companies as deleted (hard_deletes: invalidate).
    conn.execute("TRUNCATE bronze.filing_manifest, ops.answers CASCADE")
    conn.execute(
        "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end, role)"
        " VALUES (%s, 'MSFT', 'MICROSOFT CORP', '0630', 'current') ON CONFLICT (cik) DO NOTHING",
        (CIK,),
    )
    with gzip.open(FIX / "xbrl" / "MSFT-companyfacts.json.gz") as f:
        load_company(conn, CIK, json.load(f), "0630")
    for acc, form, filed in (
        (K25, "10-K", date(2025, 7, 30)),
        (K26, "10-K", date(2026, 7, 29)),
        (EIGHT_K, "8-K", RECENT),
    ):
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, primary_doc,"
            " status, items) VALUES (%s, %s, %s, %s, %s, 'parsed', %s)",
            (acc, CIK, form, filed, f"{acc}.htm", ["5.02"] if form == "8-K" else None),
        )
    chunk = {}
    for acc, fy in ((K25, 2025), (K26, 2026)):
        sec = conn.execute(
            "INSERT INTO silver.filing_sections (accession_no, cik, form, fiscal_year,"
            " fiscal_period, item, title, text, char_count, text_hash, anchor) VALUES"
            " (%s, %s, '10-K', %s, 'FY', '1A', 'Risk Factors', 'risk text', 9, %s, 'item1a')"
            " RETURNING section_id",
            (acc, CIK, fy, "0" * 64),
        ).fetchone()["section_id"]
        chunk[acc] = conn.execute(
            "INSERT INTO silver.chunks (section_id, ordinal, text, token_count, char_start,"
            " char_end, accession_no, cik, fiscal_year, fiscal_period, form, item) VALUES"
            " (%s, 0, 'risk text', 2, 0, 9, %s, %s, %s, 'FY', '10-K', '1A') RETURNING chunk_id",
            (sec, acc, CIK, fy),
        ).fetchone()["chunk_id"]

    def risk(acc, fy, ordinal, title, category):
        return conn.execute(
            "INSERT INTO silver.risk_factors (accession_no, cik, fiscal_year, title, category,"
            " summary, chunk_ids, prompt_version, model, ordinal) VALUES"
            " (%s, %s, %s, %s, %s, %s, %s, 'extract_risks_v1', 'test', %s) RETURNING risk_id",
            (acc, CIK, fy, title, category, f"Summary of {title}", [chunk[acc]], ordinal),
        ).fetchone()["risk_id"]

    cloud25 = risk(K25, 2025, 1, "Cloud competition", "competition")
    pandemic = risk(K25, 2025, 2, "Pandemics could disrupt operations", "macro")
    cloud26 = risk(K26, 2026, 1, "Cloud and AI competition intensifies", "competition")
    ai_rules = risk(K26, 2026, 2, "New AI regulation could limit products", "regulatory")
    conn.execute(
        "INSERT INTO silver.filing_changes (accession_no, prior_accession_no, cik, ticker,"
        " fiscal_year, prior_fiscal_year, section_stats, detector_version) VALUES"
        " (%s, %s, %s, 'MSFT', 2026, 2025, %s, 'v2')",
        (K26, K25, CIK, Jsonb({"1A": {"same": 3, "added": 1, "removed": 1, "rewritten": 1}})),
    )
    for change, rid, prior, sim in (
        ("rewritten", cloud26, cloud25, 0.91),
        ("new", ai_rules, None, None),
        ("removed", None, pandemic, None),
    ):
        conn.execute(
            "INSERT INTO silver.risk_changes VALUES (%s, %s, %s, %s, %s)",
            (K26, change, rid, prior, sim),
        )
    conn.execute(
        "INSERT INTO silver.number_moves VALUES (%s, 'operating_margin', 'Operating margin',"
        " 2026, 46.7, 44.6, 2.1, 2, %s)",
        (K26, ["f:MSFT:operating_margin:FY2025", "f:MSFT:operating_margin:FY2026"]),
    )
    conn.execute(
        "INSERT INTO silver.change_reports (accession_no, report, citations, model,"
        " prompt_version) VALUES (%s, %s, %s, 'test', 'explain_changes_v1')",
        (
            K26,
            "## Risk factors\n- A new risk covers AI regulation [r:1].",
            Jsonb({"r:1": {"kind": "risk", "title": "New AI regulation", "sec_url": "u"}}),
        ),
    )
    conn.execute(
        "INSERT INTO ops.alerts (accession_no, cik, ticker, kind, form, items, filed_at,"
        " subject, body, recipients, channel, status, attempts, sent_at) VALUES (%s, %s,"
        " 'MSFT', '8-K', '8-K', '{5.02}', %s, 'subject', 'body', '{x}', 'log', 'sent', 1, now())",
        (EIGHT_K, CIK, RECENT),
    )
    conn.execute(
        "INSERT INTO ops.answers (answer_id, question, route) VALUES (%s, 'q?', 'text')",
        (ANSWER,),
    )


@pytest.fixture(scope="module")
def client(pg_url, tmp_path_factory):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        _reset_gold(conn)
        _seed(conn)
        result = dbt_wap(pg_url, target_path=str(tmp_path_factory.mktemp("dbt")))
        assert result.ok, result.failures
        assert "gold.mart_company_snapshot" in result.published

        @contextmanager
        def test_connect(*_, **kw):
            with connect(pg_url, **kw) as c:
                yield c

        mp = pytest.MonkeyPatch()
        mp.setattr(api, "connect", test_connect)
        try:
            yield TestClient(api.app), conn
        finally:
            mp.undo()
            _reset_gold(conn)


def test_companies(client):
    http, conn = client
    gold = conn.execute(
        "SELECT revenue, operating_margin FROM gold.fct_financials"
        " WHERE ticker = 'MSFT' AND fiscal_period = 'FY' ORDER BY fiscal_year DESC LIMIT 1"
    ).fetchone()
    msft = next(c for c in http.get("/companies").json() if c["ticker"] == "MSFT")
    assert msft["ticker"] == "MSFT" and msft["latest"]["fiscal_year"] == 2026
    assert msft["latest"]["revenue"] == float(gold["revenue"])
    assert msft["latest"]["operating_margin_pct"] == pytest.approx(
        float(gold["operating_margin"]) * 100
    )
    assert msft["risks"] == {
        "fiscal_year": 2026, "risk_count": 2, "new_risk_count": 1, "removed_risk_count": 1,
    }  # fmt: skip
    assert msft["latest_10k"]["accession_no"] == K26 and msft["latest_10k"]["has_report"]
    assert msft["last_filed"] == {"10-K": "2026-07-29", "10-Q": None, "8-K": str(RECENT)}
    assert msft["alerts_30d"] == 1


def test_financials(client):
    http, _ = client
    body = http.get("/companies/MSFT/financials").json()
    years = [p["fiscal_year"] for p in body["periods"]]
    assert {2024, 2025, 2026} <= set(years) and years == sorted(years)
    fy26 = body["periods"][-1]
    assert fy26["fiscal_period"] == "FY"
    assert fy26["sources"]["revenue"]["sec_url"].startswith(
        "https://www.sec.gov/Archives/edgar/data/789019/"
    )
    quarters = http.get("/companies/MSFT/financials?period=quarterly").json()["periods"]
    assert quarters and {p["fiscal_period"] for p in quarters} <= {"Q1", "Q2", "Q3"}


def test_risks_with_change_status_and_evidence(client):
    http, _ = client
    body = http.get("/companies/msft/risks").json()
    assert body["fiscal_year"] == 2026 and body["available_fiscal_years"] == [2026, 2025]
    by_title = {r["title"]: r for r in body["risks"]}
    cloud = by_title["Cloud and AI competition intensifies"]
    assert cloud["change"] == "rewritten" and cloud["prior_title"] == "Cloud competition"
    assert by_title["New AI regulation could limit products"]["change"] == "new"
    assert cloud["evidence"][0]["sec_url"].endswith(f"/{K26}.htm#item1a")
    assert [r["title"] for r in body["removed_since_prior"]] == [
        "Pandemics could disrupt operations"
    ]
    assert body["by_category"]["regulatory"] == 1 and body["risk_count"] == 2
    old = http.get("/companies/MSFT/risks?fiscal_year=2025").json()
    assert {r["change"] for r in old["risks"]} == {None}  # nothing older to compare with
    assert http.get("/companies/MSFT/risks?fiscal_year=2019").status_code == 404


def test_filing_changes(client):
    http, _ = client
    [summary] = http.get("/changes?ticker=MSFT").json()
    assert summary["accession_no"] == K26 and summary["new_risk_count"] == 1
    body = http.get(f"/filings/{K26}/changes").json()
    rc = body["risk_changes"]
    assert [r["title"] for r in rc["new"]] == ["New AI regulation could limit products"]
    assert [r["title"] for r in rc["removed"]] == ["Pandemics could disrupt operations"]
    assert rc["rewritten"][0]["prior_title"] == "Cloud competition"
    assert body["number_moves"][0]["metric"] == "operating_margin"
    assert body["report"].startswith("## Risk factors") and "r:1" in body["report_citations"]
    assert body["sec_url"].endswith(f"/{K26}.htm") and body["prior_sec_url"].endswith(f"/{K25}.htm")
    assert body["sections"]["paragraphs_added"] == 1


def test_alerts_and_feedback(client):
    http, conn = client
    [alert] = http.get("/alerts?ticker=MSFT").json()
    assert alert["accession_no"] == EIGHT_K and alert["items"] == ["5.02"]
    r = http.post("/feedback", json={"answer_id": ANSWER, "rating": 1, "comment": "useful"})
    assert r.status_code == 201
    row = conn.execute("SELECT rating, comment FROM ops.feedback WHERE answer_id = %s",
                       (ANSWER,)).fetchone()  # fmt: skip
    assert (row["rating"], row["comment"]) == (1, "useful")
    missing = "99999999-2222-4333-8444-555555555555"
    assert http.post("/feedback", json={"answer_id": missing, "rating": -1}).status_code == 404
