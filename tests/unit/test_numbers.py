"""Numbers route: metric names match the semantic layer; formatting."""

from decimal import Decimal

import yaml

from filinglens.config import REPO_ROOT
from filinglens.copilot.numbers import (
    METRIC_DEFINITIONS,
    METRICS,
    NumberFact,
    build_numbers_context,
    filing_index_url,
    format_value,
)

MARTS = REPO_ROOT / "transform" / "models" / "marts"


def test_metric_names_are_the_semantic_layer_metrics():
    names: set[str] = set()
    for path in (MARTS / "fct_financials.yml", MARTS / "changes.yml"):
        spec = yaml.safe_load(path.read_text())
        names |= {m["name"] for m in spec.get("metrics", [])}
        for model in spec["models"]:
            names |= {m["name"] for m in model.get("metrics", [])}
    assert set(METRICS) == names
    assert set(METRIC_DEFINITIONS) == names


def test_formats():
    assert format_value(Decimal("331839000000"), "USD") == ("$331,839 million ($331.8 billion)")
    assert format_value(Decimal("-512300000"), "USD") == "-$512.3 million"
    assert format_value(Decimal("46.7808"), "percent") == "46.8%"
    assert format_value(Decimal("1.1588"), "points") == "+1.2 percentage points"
    assert format_value(Decimal("-0.28"), "points") == "-0.3 percentage points"


def test_context_lists_every_fact_with_its_id():
    f = NumberFact("f:MSFT:revenue:FY2026", "MSFT", "Microsoft", "revenue", "Revenue", 2026,
                   Decimal(1), "USD", "$1", "FY2026 (2025-07-01 to 2026-06-30)")  # fmt: skip
    ctx = build_numbers_context([f])
    assert ctx.startswith("<numbers>") and 'id="f:MSFT:revenue:FY2026"' in ctx
    assert build_numbers_context([]) == ""


def test_filing_index_url():
    assert filing_index_url("0000789019", "0001193125-26-323660") == (
        "https://www.sec.gov/Archives/edgar/data/789019/000119312526323660/"
    )


def test_counts_format_and_quarter_facts():
    from datetime import date

    from filinglens.copilot.numbers import _financial_facts, _risk_facts
    from filinglens.copilot.scope import Company

    msft = Company("MSFT", "Microsoft", ("0000789019",))
    assert format_value(Decimal(21), "count") == "21"

    def row(fy, fp, revenue, growth):
        return {"cik": "0000789019", "company_name": "Microsoft", "fiscal_year": fy,
                "fiscal_period": fp, "period_start": date(fy - 1, 7, 1),
                "period_end": date(fy - 1, 9, 30), "revenue": Decimal(revenue),
                "revenue_growth_yoy": Decimal(growth), "lineage": {}}  # fmt: skip

    rows = [row(2025, "Q1", 65e9, "0.16"), row(2026, "Q1", 77e9, "0.18"),
            row(2027, "Q1", 92e9, "0.19")]  # fmt: skip
    facts = {f.ref: f for f in _financial_facts(msft, rows, [METRICS["revenue"]])}
    q = facts["f:MSFT:revenue:FY2027Q1"]
    assert q.fiscal_period == "Q1" and q.period.startswith("FY2027 Q1 (")
    yoy = facts["f:MSFT:revenue_yoy:FY2027Q1"]
    assert yoy.label == "Revenue growth vs the same quarter a year earlier"
    assert yoy.period == "FY2026 Q1 to FY2027 Q1" and yoy.display == "19.0%"
    assert "f:MSFT:revenue_change:FY2025Q1-FY2027Q1" in facts

    mixed = [row(2026, "Q3", 82e9, "0.18"), row(2027, "Q1", 92e9, "0.19"),
             row(2027, "Q2", 95e9, "0.17")]  # fmt: skip
    refs = [f.ref for f in _financial_facts(msft, mixed, [METRICS["revenue"]])]
    assert not any("_change:" in r for r in refs)  # no window change across Q3 -> Q2

    risk_rows = [
        {"cik": "0000789019", "company_name": "Microsoft", "fiscal_year": 2025,
         "accession_no": "a25", "risk_count": 30, "new_risk_count": None,
         "removed_risk_count": None, "report_date": date(2025, 6, 30)},
        {"cik": "0000789019", "company_name": "Microsoft", "fiscal_year": 2026,
         "accession_no": "a26", "risk_count": 32, "new_risk_count": 3,
         "removed_risk_count": 1, "report_date": date(2026, 6, 30)},
    ]  # fmt: skip
    wanted = [METRICS["risk_count"], METRICS["new_risk_count"]]
    facts = {f.ref: f for f in _risk_facts(msft, risk_rows, wanted)}
    assert set(facts) == {"f:MSFT:risk_count:FY2025", "f:MSFT:risk_count:FY2026",
                          "f:MSFT:new_risk_count:FY2026"}  # fmt: skip
    assert facts["f:MSFT:new_risk_count:FY2026"].unit == "count"
    assert facts["f:MSFT:risk_count:FY2026"].sec_url.endswith("/789019/a26/")
