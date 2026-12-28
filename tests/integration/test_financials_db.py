"""XBRL facts -> dbt (gold.fct_financials, ref.company SCD2) -> numbers route, on real data.

Fixtures are trimmed copies of the SEC company-facts JSON. Expected values were checked
against the companies' 10-K income statements (Microsoft FY2026, Walmart FY2026, J&J FY2025).
"""

import gzip
import json
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from filinglens.config import REPO_ROOT, Settings
from filinglens.copilot.answer import answer_question
from filinglens.copilot.numbers import fetch_numbers
from filinglens.copilot.scope import load_companies
from filinglens.db.migrate import migrate
from filinglens.llm.client import LlmClient
from filinglens.llm.pricing import load_llm_config
from filinglens.pipeline.xbrl import load_company
from filinglens.transform import run_dbt
from tests.fakes import FakeSdk, HashEmbedder, route_reply

pytestmark = pytest.mark.integration
FIX = Path(__file__).parents[1] / "fixtures" / "xbrl"
COMPANIES = [
    ("0000789019", "MSFT", "MICROSOFT CORP", "0630"),
    ("0000200406", "JNJ", "JOHNSON & JOHNSON", "0103"),
    ("0000104169", "WMT", "Walmart Inc.", "0131"),
    ("0000320193", "AAPL", "Apple Inc.", "0925"),
]


@pytest.fixture(scope="module")
def built(pg_url, tmp_path_factory):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        for cik, ticker, name, fye in COMPANIES:
            conn.execute(
                "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (cik) DO UPDATE SET name = EXCLUDED.name",
                (cik, ticker, name, fye),
            )
            with gzip.open(FIX / f"{ticker}-companyfacts.json.gz") as f:
                load_company(conn, cik, json.load(f), fye)
    target = str(tmp_path_factory.mktemp("dbt"))
    assert run_dbt(["build"], pg_url, target_path=target)  # seeds, snapshot, models, tests
    return pg_url, target


def one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def test_loading_twice_does_not_duplicate_facts(built):
    pg_url, _ = built
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        before = one(conn, "SELECT count(*) n FROM silver.financial_facts")["n"]
        with gzip.open(FIX / "MSFT-companyfacts.json.gz") as f:
            load_company(conn, "0000789019", json.load(f), "0630")
        after = one(conn, "SELECT count(*) n FROM silver.financial_facts")["n"]
    assert before == after > 0


def test_gold_matches_the_10k_income_statements(built):
    pg_url, _ = built
    q = (
        "SELECT * FROM gold.fct_financials WHERE ticker=%s AND fiscal_year=%s"
        " AND fiscal_period='FY'"
    )
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        msft = one(conn, q, ("MSFT", 2026))
        wmt = one(conn, q, ("WMT", 2026))
        jnj = one(conn, q, ("JNJ", 2025))
    # Microsoft FY2026 10-K: revenue 331,839; operating income 155,237; gross margin 225,465
    assert msft["revenue"] == 331_839_000_000
    assert msft["operating_income"] == 155_237_000_000
    assert msft["gross_profit"] == 225_465_000_000 and not msft["gross_profit_is_derived"]
    assert msft["operating_margin"] == Decimal("0.467808")
    assert msft["revenue_growth_yoy"] == Decimal("0.177887")  # the 10-K says 18%
    assert str(msft["period_start"]) == "2025-07-01" and str(msft["period_end"]) == "2026-06-30"
    assert msft["lineage"]["revenue"]["concept"] == (
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    )
    # Walmart: total revenues 713,163; gross profit = net sales 706,413 - cost of sales 535,395
    assert wmt["revenue"] == 713_163_000_000
    assert wmt["gross_profit"] == 171_018_000_000 and wmt["gross_profit_is_derived"]
    # J&J reports no operating income in recent years: NULL, not a substitute
    assert jnj["revenue"] == 94_193_000_000
    assert jnj["operating_income"] is None and jnj["operating_margin"] is None


def test_fiscal_years_in_gold_follow_company_calendars(built):
    pg_url, _ = built
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT ticker, fiscal_year, period_end::text e FROM gold.fct_financials"
            " WHERE fiscal_period = 'FY' AND (ticker, fiscal_year) IN"
            " (('JNJ', 2022), ('JNJ', 2023), ('WMT', 2026), ('AAPL', 2026))"
            " ORDER BY ticker, fiscal_year"
        ).fetchall()
    assert [(r["ticker"], r["fiscal_year"], r["e"]) for r in rows] == [
        ("AAPL", 2026, "2026-09-26"),
        ("JNJ", 2022, "2023-01-01"),  # ends January 1 but is FY2022
        ("JNJ", 2023, "2023-12-31"),
        ("WMT", 2026, "2026-01-31"),
    ]


def test_company_snapshot_keeps_history(built):
    pg_url, target = built
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("UPDATE silver.companies SET name = 'Microsoft Corp (renamed)'"
                     " WHERE cik = '0000789019'")  # fmt: skip
        assert run_dbt(["snapshot"], pg_url, target_path=target)
        rows = conn.execute(
            "SELECT name, is_current, valid_to IS NULL open FROM ref.company"
            " WHERE cik = '0000789019' ORDER BY valid_from"
        ).fetchall()
        conn.execute("UPDATE silver.companies SET name = 'MICROSOFT CORP' WHERE cik = '0000789019'")
    assert [(r["name"], r["is_current"]) for r in rows] == [
        ("MICROSOFT CORP", False),
        ("Microsoft Corp (renamed)", True),
    ]


def test_numbers_route_returns_cited_facts(built):
    pg_url, _ = built
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        companies = load_companies(conn)
        facts = fetch_numbers(conn, [companies["MSFT"]], ["operating_margin"], last_n_years=3)
        jnj = fetch_numbers(conn, [companies["JNJ"]], ["operating_margin"], fiscal_years=[2025])
    by_ref = {f.ref: f for f in facts}
    assert by_ref["f:MSFT:operating_margin:FY2026"].display == "46.8%"
    assert by_ref["f:MSFT:operating_margin:FY2024"].display == "44.6%"
    assert by_ref["f:MSFT:operating_margin_yoy:FY2026"].display == "+1.2 percentage points"
    window = by_ref["f:MSFT:operating_margin_change:FY2024-FY2026"]
    assert window.value == Decimal("46.7808") - Decimal("44.6443")
    assert by_ref["f:MSFT:operating_margin:FY2026"].sec_url.startswith(
        "https://www.sec.gov/Archives/edgar/data/789019/"
    )
    assert jnj == []  # not reported: no fact rather than a guess


def test_both_route_answer_cites_facts(built):
    pg_url, _ = built
    sdk = FakeSdk(
        [
            route_reply("both", ["MSFT"], metrics=["operating_margin"], last_n_years=3),
            "Operating margin was 46.8% in FY2026 [f:MSFT:operating_margin:FY2026], up 2.1"
            " percentage points from FY2024 [f:MSFT:operating_margin_change:FY2024-FY2026].",
        ]
    )
    settings = Settings(_env_file=None, database_url=pg_url, llm_monthly_budget_usd=5)
    llm = LlmClient(settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk, database_url=pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("TRUNCATE ops.llm_cache")
        r = answer_question(
            conn, llm, HashEmbedder(), "How did Microsoft's operating margin change?"
        )
        logged = one(conn, "SELECT route, fact_refs, guard_passed FROM ops.answers"
                           " WHERE answer_id = %s", (r.answer_id,))  # fmt: skip
    assert r.route == "both" and r.verified, r.guard_errors
    assert [c.ref for c in r.citations] == [
        "f:MSFT:operating_margin:FY2026",
        "f:MSFT:operating_margin_change:FY2024-FY2026",
    ]
    assert r.fiscal_years == [2024, 2025, 2026]
    assert "<numbers>" in sdk.requests[1]["messages"][0]["content"]
    assert logged["guard_passed"] and "f:MSFT:operating_margin:FY2024" in logged["fact_refs"]


def test_a_number_only_in_the_question_is_not_verified(built):
    pg_url, _ = built
    reply = "Yes: operating margin was 46.8% in FY2026 [f:MSFT:operating_margin:FY2026], above 40%."
    sdk = FakeSdk([route_reply("numbers", ["MSFT"], metrics=["operating_margin"]), reply, reply])
    settings = Settings(_env_file=None, database_url=pg_url, llm_monthly_budget_usd=5)
    llm = LlmClient(settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk, database_url=pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("TRUNCATE ops.llm_cache")
        r = answer_question(
            conn, llm, HashEmbedder(), "Was Microsoft's operating margin above 40% in FY2026?"
        )
    assert not r.verified
    assert r.guard_errors == ['The number "40" does not appear in f:MSFT:operating_margin:FY2026.']


def test_out_of_scope_makes_no_answer_call(built):
    pg_url, _ = built
    sdk = FakeSdk([route_reply("out_of_scope", ["AAPL"])])
    settings = Settings(_env_file=None, database_url=pg_url, llm_monthly_budget_usd=5)
    llm = LlmClient(settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk, database_url=pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("TRUNCATE ops.llm_cache")
        r = answer_question(conn, llm, HashEmbedder(), "Should I buy Apple stock?")
    assert r.route == "out_of_scope" and "investment advice" in r.answer
    assert len(sdk.requests) == 1


def test_semantic_layer_agrees_with_gold(built, tmp_path):
    """MetricFlow's metric definitions give the same numbers as the copilot's SQL."""
    import csv

    from filinglens.transform import run_mf

    pg_url, _ = built
    assert run_dbt(["parse"], pg_url)  # writes transform/target/semantic_manifest.json
    out = tmp_path / "mf.csv"
    proc = run_mf(
        [
            "query", "--metrics", "revenue,operating_margin,revenue_growth_yoy",
            "--group-by", "metric_time__year,company_fiscal_year__ticker",
            "--where", "{{ Dimension('company_fiscal_year__ticker') }} = 'MSFT'",
            "--start-time", "2024-01-01", "--end-time", "2026-12-31",
            "--csv", str(out), "--quiet",
        ],
        pg_url,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr[-2000:]
    rows = {r["metric_time__year"][:4]: r for r in csv.DictReader(out.open())}
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        gold = {
            str(r["fiscal_year"]): r
            for r in conn.execute(
                "SELECT fiscal_year, revenue, operating_margin, revenue_growth_yoy"
                " FROM gold.fct_financials WHERE ticker = 'MSFT' AND fiscal_period = 'FY'"
                " AND fiscal_year BETWEEN 2024 AND 2026"
            )
        }
    assert set(rows) == set(gold) == {"2024", "2025", "2026"}
    for year, g in gold.items():
        m = rows[year]
        assert float(m["revenue"]) == pytest.approx(float(g["revenue"]))
        assert float(m["operating_margin"]) == pytest.approx(float(g["operating_margin"]), abs=1e-6)
        assert float(m["revenue_growth_yoy"]) == pytest.approx(
            float(g["revenue_growth_yoy"]), abs=1e-6
        )
