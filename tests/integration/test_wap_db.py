"""Write-Audit-Publish end to end, on a throwaway database with real 10-K text.

Two Apple 10-K filings (FY2025, FY2026) are staged, their risk factors "extracted" by a fake
LLM, audited and published; then deliberately broken batches are fed in and must never reach
what users see:
- a filing whose extraction cites chunks that don't exist and uses an unknown category;
- a change report with a made-up number;
- dbt: a table that suddenly loses half its rows, and an XBRL value that breaks an accounting
  identity.
"""

import gzip
import json
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from filinglens.changes.detector import changes_config, detect_changes
from filinglens.changes.explain import explain_changes
from filinglens.config import REPO_ROOT, Settings
from filinglens.copilot.retrieve import search
from filinglens.copilot.scope import resolve_scope
from filinglens.db.migrate import migrate
from filinglens.extract.risk_factors import extract_risks
from filinglens.llm.client import LlmClient
from filinglens.llm.pricing import load_llm_config
from filinglens.pipeline import ingest
from filinglens.pipeline.wap import audit_and_publish, run_status
from filinglens.pipeline.xbrl import load_company
from filinglens.transform import dbt_wap
from tests.fakes import FakeSdk, HashEmbedder

pytestmark = pytest.mark.integration
FIX = Path(__file__).parents[1] / "fixtures"
CIK = "0000320193"
ACC_25, ACC_26 = "wap-aapl-2025", "wap-aapl-2026"


class DictStore:
    def __init__(self, objects):
        self.objects = objects

    def get(self, key):
        return self.objects[key]


def risk(title, category, summary, ids=(1,)):
    return {"title": title, "category": category, "summary": summary, "chunk_ids": list(ids)}


SUPPLY = risk(
    "The Company depends on outsourcing partners for manufacturing.",
    "supply_chain",
    "Most manufacturing is done by partners in Asia; disruptions hurt supply.",
)
TAX = risk(
    "The Company is subject to changes in tax rates and new tax legislation.",
    "regulatory",
    "New tax laws and audits could raise the Company's tax expense.",
    (2,),
)
PANDEMIC = risk(
    "Public health issues, including pandemics, could disrupt operations.",
    "macro",
    "Pandemics can close stores, offices and supplier factories.",
    (3,),
)
AI_RULES = risk(
    "New laws on artificial intelligence could limit the Company's features.",
    "regulatory",
    "Evolving AI rules may restrict or delay AI features.",
    (4,),
)
FY25 = json.dumps({"risks": [SUPPLY, TAX, PANDEMIC]})
FY26 = json.dumps({"risks": [SUPPLY, TAX, AI_RULES]})  # pandemic dropped, AI rules new
BROKEN = json.dumps({"risks": [
    risk("A risk citing a chunk that does not exist", "macro", "Cites chunk 9999.", (9999,)),
    risk("A risk with an unknown category", "weather", "Storms could close stores."),
    risk("A third risk", "other", "Fine on its own, but the batch is not."),
]})  # fmt: skip


def llm_for(pg_url, replies):
    settings = Settings(_env_file=None, database_url=pg_url, llm_monthly_budget_usd=5)
    sdk = FakeSdk(replies)
    return LlmClient(settings, load_llm_config(REPO_ROOT / "config"), sdk=sdk,
                     database_url=pg_url), sdk  # fmt: skip


def count(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()["n"]


@pytest.fixture(scope="module")
def published(pg_url):
    migrate(pg_url)
    with gzip.open(FIX / "filings" / "AAPL-10k.htm.gz") as f:
        store = DictStore({"k/aapl.htm": f.read()})
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "TRUNCATE silver.filing_sections, bronze.filing_manifest, silver.filing_changes,"
            " audit.filing_sections, audit.risk_factors, audit.risk_extractions,"
            " audit.change_reports, ops.llm_cache CASCADE"
        )
        conn.execute(
            "INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end) VALUES"
            " (%s, 'AAPL', 'Apple Inc.', '0925') ON CONFLICT DO NOTHING",
            (CIK,),
        )
        for acc, day in ((ACC_25, date(2025, 9, 27)), (ACC_26, date(2026, 9, 26))):
            conn.execute(
                "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at,"
                " report_date, primary_doc, object_key, status) VALUES (%s, %s, '10-K', %s, %s,"
                " 'aapl.htm', 'k/aapl.htm', 'downloaded')",
                (acc, CIK, day, day),
            )
        staged = ingest.stage_filings(conn, store, HashEmbedder())
        assert staged.rows_out == 2
        # staged rows are not visible to the copilot yet
        assert count(conn, "SELECT count(*) n FROM silver.chunks") == 0
        llm, _ = llm_for(pg_url, [FY25, FY26])
        extracted = extract_risks(conn, llm)
        assert extracted.rows_out == 2
        result = audit_and_publish(conn)
    return pg_url, store, result


def test_clean_batch_is_published(published):
    pg_url, _, result = published
    assert (result.rows_out, result.rows_rejected) == (2, 0)
    with psycopg.connect(pg_url, row_factory=dict_row) as conn:
        assert count(conn, "SELECT count(*) n FROM silver.chunks") > 100
        assert count(conn, "SELECT count(*) n FROM silver.risk_factors") == 6
        assert count(conn, "SELECT count(*) n FROM audit.chunks") == 0  # staging cleared
        statuses = conn.execute("SELECT DISTINCT status FROM bronze.filing_manifest").fetchall()
        assert statuses == [{"status": "parsed"}]
        # every published risk cites a published chunk of its own filing
        orphans = count(
            conn,
            """
            SELECT count(*) n FROM silver.risk_factors r, unnest(r.chunk_ids) cid
            WHERE NOT EXISTS (SELECT 1 FROM silver.chunks k
                              WHERE k.chunk_id = cid AND k.accession_no = r.accession_no)""",
        )
    assert orphans == 0


def test_broken_batch_never_reaches_users(published):
    pg_url, store, _ = published
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        before_chunks = [
            r["chunk_id"]
            for r in conn.execute(
                "SELECT chunk_id FROM silver.chunks WHERE accession_no = %s ORDER BY 1", (ACC_26,)
            )
        ]
        before_risks = conn.execute(
            "SELECT risk_id, title FROM silver.risk_factors WHERE accession_no = %s ORDER BY 1",
            (ACC_26,)).fetchall()  # fmt: skip
        scope = resolve_scope(conn, "Apple supply chain risks")
        hits_before = [h.chunk_id for h in search(conn, HashEmbedder(), "suppliers", scope)]

        # a new run of the FY2026 filing, whose extraction comes back broken (twice)
        conn.execute("UPDATE bronze.filing_manifest SET status = 'downloaded'"
                     " WHERE accession_no = %s", (ACC_26,))  # fmt: skip
        conn.execute("TRUNCATE ops.llm_cache")
        ingest.stage_filings(conn, store, HashEmbedder())
        llm, sdk = llm_for(pg_url, [BROKEN, BROKEN])
        extract_risks(conn, llm)
        assert len(sdk.requests) == 2  # one retry with the errors listed
        result = audit_and_publish(conn)
        ingest.record_run(conn, "test", "audit_publish", "broken", result,
                          status=run_status(result))  # fmt: skip

        assert (result.rows_out, result.rows_rejected) == (0, 1)
        manifest = conn.execute("SELECT status, error FROM bronze.filing_manifest"
                                " WHERE accession_no = %s", (ACC_26,)).fetchone()  # fmt: skip
        assert manifest["status"] == "failed"
        assert "cites chunks not in this filing: [0]" in manifest["error"]
        assert "category" in manifest["error"]
        run = conn.execute("SELECT status, rows_rejected, detail FROM ops.pipeline_runs"
                           " WHERE run_key = 'broken'").fetchone()  # fmt: skip
        assert run["status"] == "blocked" and ACC_26 in run["detail"]["blocked"]

        # users see exactly what they saw before
        after_chunks = [
            r["chunk_id"]
            for r in conn.execute(
                "SELECT chunk_id FROM silver.chunks WHERE accession_no = %s ORDER BY 1", (ACC_26,)
            )
        ]
        after_risks = conn.execute(
            "SELECT risk_id, title FROM silver.risk_factors WHERE accession_no = %s ORDER BY 1",
            (ACC_26,)).fetchall()  # fmt: skip
        hits_after = [h.chunk_id for h in search(conn, HashEmbedder(), "suppliers", scope)]
        assert after_chunks == before_chunks and after_risks == before_risks
        assert hits_after == hits_before
        # the blocked rows stay in audit for inspection
        assert count(conn, "SELECT count(*) n FROM audit.risk_factors WHERE accession_no = %s",
                     (ACC_26,)) == 3  # fmt: skip


def test_changes_are_detected_and_explained(published):
    pg_url, _, _ = published
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        result = detect_changes(conn, HashEmbedder(), {**changes_config(), "risk_match": 0.6})
        assert result.rows_out == 1
        fc = conn.execute("SELECT * FROM silver.filing_changes").fetchone()
        assert (fc["accession_no"], fc["prior_accession_no"]) == (ACC_26, ACC_25)
        assert fc["section_stats"]["1A"]["added"] == 0  # same text both years
        kinds = {
            r["change_type"]: r["n"]
            for r in conn.execute(
                "SELECT change_type, count(*) n FROM silver.risk_changes GROUP BY 1"
            )
        }
        assert kinds == {"unchanged": 2, "new": 1, "removed": 1}
        # detection is idempotent
        assert detect_changes(conn, HashEmbedder()).rows_in == 0

        made_up = "- Apple's revenue grew 99.9% as it added an AI risk factor [r:1]."
        llm, sdk = llm_for(pg_url, [made_up, made_up])
        blocked = explain_changes(conn, llm, changes_config())
        assert (blocked.rows_out, blocked.rows_rejected) == (0, 1)
        assert count(conn, "SELECT count(*) n FROM silver.change_reports") == 0
        ctx = sdk.requests[0]["messages"][0]["content"]
        assert '<risk id="r:1" change="new"' in ctx and "artificial intelligence" in ctx
        assert '<risk id="r:2" change="removed"' in ctx and "pandemics" in ctx.lower()
        assert sdk.requests[0]["model"] == "claude-sonnet-5-6"

        good = ("Apple's FY2026 10-K adds one risk factor and drops one [r:1, r:2].\n"
                "- New: laws on artificial intelligence could limit features [r:1].\n"
                "- Removed: the risk factor on pandemics [r:2].")  # fmt: skip
        llm, _ = llm_for(pg_url, [good])
        ok = explain_changes(conn, llm, changes_config(), retry_blocked=True)
        assert ok.rows_out == 1
        report = conn.execute("SELECT report, citations FROM silver.change_reports").fetchone()
        assert report["report"] == good
        assert report["citations"]["r:1"]["kind"] == "risk"
        assert report["citations"]["r:1"]["change"] == "new"
        assert report["citations"]["r:2"]["sec_url"].startswith(
            "https://www.sec.gov/Archives/edgar/data/320193/"
        )
        assert count(conn, "SELECT count(*) n FROM audit.change_reports") == 0


def test_dbt_publishes_gold_only_when_every_test_passes(published, tmp_path):
    pg_url, _, _ = published
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as conn:
        with gzip.open(FIX / "xbrl" / "MSFT-companyfacts.json.gz") as f:
            conn.execute("INSERT INTO silver.companies (cik, ticker, name, fiscal_year_end)"
                         " VALUES ('0000789019', 'MSFT', 'MICROSOFT CORP', '0630')"
                         " ON CONFLICT DO NOTHING")  # fmt: skip
            load_company(conn, "0000789019", json.load(f), "0630")

        first = dbt_wap(pg_url, target_path=str(tmp_path / "1"))
        assert first.ok, first.failures
        assert "gold.mart_filing_changes" in first.published
        mart = conn.execute("SELECT * FROM gold.mart_filing_changes").fetchone()
        assert mart["accession_no"] == ACC_26 and mart["has_report"]
        assert (mart["new_risk_count"], mart["removed_risk_count"]) == (1, 1)
        assert mart["new_risk_titles"] == [AI_RULES["title"]]
        profile = conn.execute("SELECT fiscal_year, risk_count, new_risk_count, regulatory_risks"
                               " FROM gold.fct_risk_profile ORDER BY 1").fetchall()  # fmt: skip
        assert [tuple(r.values()) for r in profile] == [(2025, 3, None, 1), (2026, 3, 1, 2)]
        gp = "SELECT gross_profit FROM gold.fct_financials WHERE ticker = 'MSFT'" \
             " AND fiscal_year = 2026 AND fiscal_period = 'FY'"  # fmt: skip
        gross_profit = conn.execute(gp).fetchone()["gross_profit"]

        # broken batch 1: an accounting identity fails (gross profit above revenue)
        conn.execute("UPDATE silver.financial_facts SET value = value * 10"
                     " WHERE cik = '0000789019' AND concept = 'us-gaap:GrossProfit'")  # fmt: skip
        bad = dbt_wap(pg_url, target_path=str(tmp_path / "2"))
        assert not bad.ok and bad.stage == "audit"
        assert any("assert_financials_sane" in f for f in bad.failures)
        assert conn.execute(gp).fetchone()["gross_profit"] == gross_profit  # gold unchanged
        conn.execute("UPDATE silver.financial_facts SET value = value / 10"
                     " WHERE cik = '0000789019' AND concept = 'us-gaap:GrossProfit'")  # fmt: skip

        # broken batch 2: half the risk profile disappears (> 20% shrink)
        conn.execute("DELETE FROM silver.risk_factors WHERE accession_no = %s", (ACC_25,))
        shrunk = dbt_wap(pg_url, target_path=str(tmp_path / "3"))
        assert not shrunk.ok
        assert any("max_shrink_fct_risk_profile" in f for f in shrunk.failures)
        assert count(conn, "SELECT count(*) n FROM gold.fct_risk_profile") == 2  # unchanged
