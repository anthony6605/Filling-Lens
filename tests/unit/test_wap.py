"""Write-Audit-Publish checks (filings) and the dbt publish list, without a database."""

from decimal import Decimal

from filinglens.copilot.guard import check_report
from filinglens.copilot.numbers import NumberFact
from filinglens.pipeline.ingest import pipeline_config
from filinglens.pipeline.wap import StagedFiling, audit_filing
from filinglens.transform import failed_nodes, publishable

CFG = pipeline_config()


def good_filing() -> StagedFiling:
    f = StagedFiling("acc-1")
    f.section_chars = {"1": 30_000, "1A": 60_000, "7": 50_000, "15": 900}
    f.chunks_per_item = {"1": 20, "1A": 40, "7": 30}
    f.chunk_ids = set(range(100, 190))
    f.extraction = {"status": "ok", "error": None}
    f.risks = [
        {"ordinal": n, "title": f"Risk {n} heading", "category": "macro",
         "summary": "The economy could weaken and reduce demand.", "chunk_ids": [100 + n]}
        for n in range(1, 6)
    ]  # fmt: skip
    return f


def test_good_filing_passes():
    assert audit_filing(good_filing(), CFG) == []


def test_short_or_missing_sections_block():
    f = good_filing()
    f.section_chars["7"] = 1500
    del f.section_chars["1A"]
    problems = audit_filing(f, CFG)
    assert "item 1A missing" in problems
    assert "item 7 has 1500 chars (min 2000)" in problems


def test_missing_chunks_and_embeddings_block():
    f = good_filing()
    f.chunks_per_item.pop("1")
    f.chunks_without_embedding = 3
    problems = audit_filing(f, CFG)
    assert "item 1 has no chunks" in problems and "3 chunks have no embedding" in problems


def test_extraction_must_have_run_and_succeeded():
    f = good_filing()
    f.extraction = None
    assert audit_filing(f, CFG) == ["risk factors were not extracted"]
    f.extraction = {"status": "failed", "error": "stop_reason refusal"}
    assert audit_filing(f, CFG) == ["risk extraction failed: stop_reason refusal"]


def test_bad_llm_output_blocks():
    f = good_filing()
    f.risks[0]["category"] = "weather"
    f.risks[1]["summary"] = "word " * 60
    f.risks[2]["chunk_ids"] = [999_999]  # a chunk of another filing
    f.risks = f.risks[:3]
    problems = audit_filing(f, CFG)
    assert any(p.startswith("risk 1: category") for p in problems)
    assert any(p.startswith("risk 2: summary") and "60 words" in p for p in problems)
    assert "risk 3 cites chunks not in this filing: [999999]" in problems
    assert "3 risk factors extracted (min 3)" not in problems


def test_too_few_risks_block():
    f = good_filing()
    f.risks = f.risks[:2]
    assert "2 risk factors extracted (min 3)" in audit_filing(f, CFG)


# ----------------------------------------------------------------------------- dbt publish
MANIFEST = {
    "nodes": {
        "model.filinglens.fct_financials": {
            "resource_type": "model", "name": "fct_financials", "alias": "fct_financials",
            "schema": "audit", "config": {"materialized": "table", "schema": "gold"},
        },
        "model.filinglens.company": {
            "resource_type": "model", "name": "company", "alias": "company",
            "schema": "audit", "config": {"materialized": "view", "schema": "ref"},
        },
        "model.filinglens.int_financial_metrics": {
            "resource_type": "model", "name": "int_financial_metrics", "alias": "x",
            "schema": "audit", "config": {"materialized": "ephemeral", "schema": "gold"},
        },
        "seed.filinglens.concept_map": {
            "resource_type": "seed", "name": "concept_map", "alias": "concept_map",
            "schema": "audit", "config": {"materialized": "seed", "schema": "ref"},
        },
        "model.filinglens.not_built": {
            "resource_type": "model", "name": "not_built", "alias": "not_built",
            "schema": "audit", "config": {"materialized": "table", "schema": "gold"},
        },
        "test.filinglens.unique_x": {"resource_type": "test", "name": "unique_x"},
    }
}  # fmt: skip
RUN_RESULTS = {
    "results": [
        {"unique_id": "model.filinglens.fct_financials", "status": "success"},
        {"unique_id": "model.filinglens.company", "status": "success"},
        {"unique_id": "model.filinglens.int_financial_metrics", "status": "success"},
        {"unique_id": "seed.filinglens.concept_map", "status": "success"},
        {"unique_id": "test.filinglens.unique_x", "status": "fail", "message": "Got 2 results"},
    ]
}


def test_10q_needs_mdna_but_no_risk_extraction():
    f = StagedFiling("acc-q", form="10-Q")
    f.section_chars = {"I-1": 40_000, "I-2": 30_000, "II-1A": 3_000, "II-6": 500}
    f.chunks_per_item = {"I-1": 20, "I-2": 15, "II-1A": 2}
    f.extraction = None  # 10-Qs are not sent to the LLM
    assert audit_filing(f, CFG) == []
    del f.section_chars["I-2"]
    f.chunks_per_item.pop("II-1A")
    assert audit_filing(f, CFG) == ["item I-2 missing", "item II-1A has no chunks"]


def test_publishable_lists_built_tables_views_and_seeds():
    assert publishable(MANIFEST, RUN_RESULTS) == [
        ("company", "ref"),
        ("concept_map", "ref"),
        ("fct_financials", "gold"),
    ]


def test_failed_nodes_lists_failing_tests():
    assert failed_nodes(RUN_RESULTS) == ["test.filinglens.unique_x: fail Got 2 results"]


# ----------------------------------------------------------------------------- report guard
def test_report_guard_checks_risk_paragraph_and_fact_ids():
    fact = NumberFact("f:MSFT:operating_margin_yoy:FY2026", "MSFT", "Microsoft",
                      "operating_margin_yoy", "Operating margin change", 2026,
                      Decimal("1.16"), "points", "+1.2 percentage points",
                      "FY2025 to FY2026")  # fmt: skip
    sources = {"r:1": "AI regulation. New AI laws in 12 countries.",
               "s:1": "Item 1A: 140 paragraphs unchanged, 9 added."}  # fmt: skip
    facts = {fact.ref: fact}
    ok = check_report(
        "- Microsoft added a risk on AI laws in 12 countries [r:1].\n"
        "- Item 1A gained 9 paragraphs [s:1].\n"
        f"- Operating margin rose 1.2 percentage points [{fact.ref}].",
        sources,
        facts,
    )
    assert ok.passed, ok.errors
    assert ok.cited_sources == ["r:1", "s:1"]
    bad = check_report("Margins rose 3.0 percentage points [r:1]. See [p:4].", sources, facts)
    assert not bad.passed
    assert any("p:4" in e for e in bad.errors) and any('"3.0"' in e for e in bad.errors)
    uncited = check_report("Microsoft changed its risk factors.", sources, facts)
    assert uncited.errors == ["The answer cites nothing. Cite every claim."]
