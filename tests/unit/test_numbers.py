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

SEMANTIC = REPO_ROOT / "transform" / "models" / "marts" / "fct_financials.yml"


def test_metric_names_are_the_semantic_layer_metrics():
    spec = yaml.safe_load(SEMANTIC.read_text())
    names = {m["name"] for m in spec.get("metrics", [])}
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
