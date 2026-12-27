import gzip
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from filinglens.config import REPO_ROOT, Settings
from filinglens.copilot.answer import answer_question
from filinglens.copilot.retrieve import search
from filinglens.copilot.scope import resolve_scope
from filinglens.db.migrate import migrate
from filinglens.llm.client import LlmClient
from filinglens.llm.pricing import load_llm_config
from filinglens.pipeline import ingest
from filinglens.pipeline.wap import audit_and_publish
from tests.fakes import FakeSdk, HashEmbedder, route_reply

pytestmark = pytest.mark.integration
FIX = Path(__file__).parents[1] / "fixtures" / "filings"


class DictStore:
    def __init__(self, objects):
        self.objects = objects

    def get(self, key):
        return self.objects[key]


def _seed(conn, acc, fy_report, html_key):
    conn.execute(
        "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end) VALUES"
        " ('0000320193', 'AAPL', 'Apple Inc.', '0925') ON CONFLICT DO NOTHING"
    )
    conn.execute(
        "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, report_date,"
        " primary_doc, object_key, status) VALUES (%s, '0000320193', '10-K', %s, %s,"
        " 'aapl.htm', %s, 'downloaded')",
        (acc, fy_report, fy_report, html_key),
    )


@pytest.fixture(scope="module")
def loaded(pg_url):
    """Real Apple 10-K fixture processed twice under two fiscal years, with a fake embedder."""
    migrate(pg_url)
    with gzip.open(FIX / "AAPL-10k.htm.gz") as f:
        html = f.read()
    store = DictStore({"k/aapl.htm": html})
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "TRUNCATE silver.filing_sections, bronze.filing_manifest, audit.filing_sections,"
            " audit.risk_factors, audit.risk_extractions CASCADE"
        )
        _seed(conn, "acc-2026", date(2026, 9, 26), "k/aapl.htm")
        _seed(conn, "acc-2025", date(2025, 9, 27), "k/aapl.htm")
        staged = ingest.stage_filings(conn, store, HashEmbedder())
        assert staged.rows_out == 2
        result = audit_and_publish(conn, require_risks=False)  # extraction: test_wap_db
    return pg_url, store, result


def test_process_parses_and_embeds(loaded):
    pg_url, _, result = loaded
    assert (result.rows_out, result.rows_rejected) == (2, 0)
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        r = conn.execute(
            "SELECT count(*) n, count(DISTINCT item) items, min(fiscal_year) lo,"
            " max(fiscal_year) hi FROM silver.chunks"
        ).fetchone()
        assert r["n"] > 100 and r["items"] >= 5 and (r["lo"], r["hi"]) == (2025, 2026)
        statuses = conn.execute("SELECT DISTINCT status FROM bronze.filing_manifest").fetchall()
        assert statuses == [{"status": "parsed"}]
        anchor = conn.execute(
            "SELECT anchor FROM silver.filing_sections WHERE item='1A' LIMIT 1"
        ).fetchone()["anchor"]
        assert anchor


def test_reprocess_is_idempotent(loaded):
    pg_url, store, _ = loaded
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        before = conn.execute("SELECT count(*) n FROM silver.chunks").fetchone()["n"]
        ingest.stage_filings(conn, store, HashEmbedder(), reprocess=True)
        audit_and_publish(conn, require_risks=False)
        after = conn.execute("SELECT count(*) n FROM silver.chunks").fetchone()["n"]
    assert before == after


def test_filing_without_required_items_is_rejected(loaded):
    pg_url, _, _ = loaded
    store = DictStore(
        {"k/bad.htm": b"<html><body><p>Item 1. Business</p><p>Tiny.</p></body></html>"}
    )
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, report_date,"
            " primary_doc, object_key, status) VALUES ('acc-bad', '0000320193', '10-K',"
            " '2024-11-01', '2024-09-28', 'bad.htm', 'k/bad.htm', 'downloaded')"
        )
        ingest.stage_filings(conn, store, HashEmbedder())
        result = audit_and_publish(conn, require_risks=False)
        row = conn.execute(
            "SELECT status, error FROM bronze.filing_manifest WHERE accession_no='acc-bad'"
        ).fetchone()
        n = conn.execute(
            "SELECT count(*) n FROM silver.filing_sections WHERE accession_no='acc-bad'"
        ).fetchone()["n"]
    assert result.rows_rejected == 1
    assert row["status"] == "failed" and "audit: item 1A missing" in row["error"]
    assert n == 0


def test_search_filters_by_year_before_ranking(loaded):
    pg_url, _, _ = loaded
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        latest = resolve_scope(conn, "Apple supply chain risks")
        assert latest.fiscal_years == ()
        hits = search(conn, HashEmbedder(), "supply chain suppliers components", latest)
        assert hits and {h.fiscal_year for h in hits} == {2026}  # latest by default
        older = resolve_scope(conn, "Apple supply chain risks in FY2025")
        hits = search(conn, HashEmbedder(), "supply chain suppliers components", older)
        assert {h.fiscal_year for h in hits} == {2025}
        assert all(
            h.sec_url.startswith("https://www.sec.gov/Archives/edgar/data/320193/") for h in hits
        )


def test_answer_retries_once_when_guard_fails(loaded):
    pg_url, _, _ = loaded
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("TRUNCATE ops.llm_cache")
        scope = resolve_scope(conn, "Apple supply chain")
        first = search(conn, HashEmbedder(), "Apple supply chain", scope)[0]
        sdk = FakeSdk(
            [
                route_reply("text", ["AAPL"]),
                "Apple sold 999,999 phones [c:1].",  # unknown id and made-up number
                f"Apple describes supplier concentration [c:{first.chunk_id}].",
            ]
        )
        settings = Settings(_env_file=None, database_url=pg_url, llm_monthly_budget_usd=5)
        llm = LlmClient(
            settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk, database_url=pg_url
        )
        r = answer_question(conn, llm, HashEmbedder(), "Apple supply chain")
        logged = conn.execute(
            "SELECT guard_passed, route, companies FROM ops.answers WHERE answer_id=%s",
            (r.answer_id,),
        ).fetchone()
    assert r.llm_calls == 3 and r.verified  # route + answer + one retry
    assert sdk.requests[0]["model"] == "claude-haiku-5-5"
    assert "failed these checks" in sdk.requests[2]["messages"][-1]["content"]
    assert [c.chunk_id for c in r.citations] == [first.chunk_id]
    assert logged == {"guard_passed": True, "route": "text", "companies": ["AAPL"]}


def test_question_without_company_skips_the_answer_call(loaded):
    pg_url, _, _ = loaded
    sdk = FakeSdk([route_reply("text", [])])
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        settings = Settings(_env_file=None, database_url=pg_url)
        llm = LlmClient(
            settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk, database_url=pg_url
        )
        r = answer_question(conn, llm, HashEmbedder(), "What are the biggest risks?")
    assert r.route == "needs_company"
    assert [q["model"] for q in sdk.requests] == ["claude-haiku-5-5"]  # the router only


def test_10q_is_published_without_extraction_and_searched_separately(loaded):
    from filinglens.copilot.scope import Scope
    from filinglens.extract.risk_factors import _PENDING_SQL

    pg_url, _, _ = loaded
    with gzip.open(FIX / "AAPL-10q.htm.gz") as f:
        store = DictStore({"k/aapl-q.htm": f.read()})
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, report_date,"
            " primary_doc, object_key, status) VALUES ('acc-q3', '0000320193', '10-Q',"
            " '2026-07-31', '2026-06-27', 'aapl-q.htm', 'k/aapl-q.htm', 'downloaded')"
        )
        assert ingest.stage_filings(conn, store, HashEmbedder()).rows_out == 1
        pending = conn.execute(_PENDING_SQL, (["10-K"],)).fetchall()
        assert "acc-q3" not in {r["accession_no"] for r in pending}  # no LLM call for 10-Qs
        result = audit_and_publish(conn, require_risks=True)  # risks are a 10-K rule only
        assert (result.rows_out, result.rows_rejected) == (1, 0)
        row = conn.execute(
            "SELECT fiscal_year, fiscal_period, count(*) n FROM silver.chunks"
            " WHERE accession_no = 'acc-q3' GROUP BY 1, 2"
        ).fetchone()
        assert (row["fiscal_year"], row["fiscal_period"]) == (2026, "Q3") and row["n"] > 10

        apple = resolve_scope(conn, "Apple").companies
        q = "supply chain suppliers components"
        annual = search(conn, HashEmbedder(), q, Scope(apple, ()))
        assert annual and {(h.form, h.fiscal_year) for h in annual} == {("10-K", 2026)}
        quarterly = search(conn, HashEmbedder(), q, Scope(apple, (), ("1A",), forms=("10-Q",)))
        assert quarterly and {h.accession_no for h in quarterly} == {"acc-q3"}
        assert {h.period for h in quarterly} == {"FY2026 Q3"}
        assert "II-1A" in {h.item for h in quarterly}  # 10-K item 1A mapped to Part II 1A


class FakeEdgar:
    """Serves fixture documents by file name and stores them where the client would."""

    def __init__(self, store: DictStore, docs: dict[str, bytes]):
        self.store, self.docs, self.urls = store, docs, []

    def fetch(self, url, *, ttl=None, key=None):
        from types import SimpleNamespace

        self.urls.append(url)
        name = url.rsplit("/", 1)[1]
        data = self.docs.get(name, b"<html></html>" if name.endswith("-index.htm") else None)
        if data is None:
            raise KeyError(url)
        if key:
            self.store.objects[key] = data
        return SimpleNamespace(data=data)


def test_annual_report_exhibit_fills_the_items_it_holds(loaded):
    """Wells Fargo's 10-K points to its annual report (Exhibit 13) for Items 1A and 7: the
    exhibit is found in the filing index and downloaded, the failed filing is staged again,
    and its sections come from the exhibit, with citations linking to it."""
    from filinglens.copilot.scope import Scope

    pg_url, _, _ = loaded
    acc, cik = "0000072971-26-000133", "0000072971"
    key = f"bronze/filings/{cik}/{acc}/wfc-20251231_d2.htm"
    with gzip.open(FIX / "WFC-10k.htm.gz") as f:
        store = DictStore({key: f.read()})
    docs = {}
    for name, fixture in [(f"{acc}-index.htm", "WFC-10k-index"), ("wfc-20251231.htm",
                          "WFC-10k-ex13")]:  # fmt: skip
        with gzip.open(FIX / f"{fixture}.htm.gz") as f:
            docs[name] = f.read()
    client = FakeEdgar(store, docs)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end) VALUES"
            " (%s, 'WFC', 'Wells Fargo & Company', '1231') ON CONFLICT DO NOTHING",
            (cik,),
        )
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, report_date,"
            " primary_doc, object_key, status, error) VALUES (%s, %s, '10-K', '2026-02-24',"
            " '2025-12-31', 'wfc-20251231_d2.htm', %s, 'failed', 'audit: item 1A has 229 chars')",
            (acc, cik, key),
        )
        found = ingest.download_exhibits(conn, client)
        assert found.rows_out == 1 and found.rows_rejected == 0
        row = conn.execute(
            "SELECT exhibit_docs, status FROM bronze.filing_manifest WHERE accession_no=%s", (acc,)
        ).fetchone()
        assert row == {"exhibit_docs": ["wfc-20251231.htm"], "status": "downloaded"}
        assert f"bronze/filings/{cik}/{acc}/wfc-20251231.htm" in store.objects
        # every filing's index is read once
        n = len(client.urls)
        assert ingest.download_exhibits(conn, client).rows_in == 0 and len(client.urls) == n

        assert ingest.stage_filings(conn, store, HashEmbedder()).rows_out == 1
        sections = {
            r["item"]: r
            for r in conn.execute(
                "SELECT item, method, source_doc, anchor, char_count FROM audit.filing_sections"
                " WHERE accession_no=%s",
                (acc,),
            )
        }
        for item in ("1A", "7"):
            assert sections[item]["method"] == "reference"
            assert sections[item]["source_doc"] == "wfc-20251231.htm"
            assert sections[item]["anchor"] is None and sections[item]["char_count"] > 50_000
        assert sections["2"]["source_doc"] is None  # Item 2 is in the 10-K itself

        result = audit_and_publish(conn, require_risks=False)
        assert (result.rows_out, result.rows_rejected) == (1, 0)
        wfc = resolve_scope(conn, "WFC").companies
        hits = search(conn, HashEmbedder(), "investment risk", Scope(wfc, (), ("1A",)))
        assert hits and {h.item for h in hits} == {"1A"}
        assert {h.sec_url for h in hits} == {
            "https://www.sec.gov/Archives/edgar/data/72971/000007297126000133/wfc-20251231.htm"
        }
