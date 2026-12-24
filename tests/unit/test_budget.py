from decimal import Decimal

import pytest

from filinglens.config import REPO_ROOT
from filinglens.llm.budget import BudgetExceededError, check_budget, worst_case_cost
from filinglens.llm.pricing import load_llm_config

HAIKU = "claude-haiku-5-5"
CFG = load_llm_config(REPO_ROOT / "config")


def test_worst_case_uses_standard_tier_up_to_100k():
    cost = worst_case_cost(CFG, HAIKU, prompt_tokens=100_000, max_output_tokens=10_000)
    assert cost == Decimal("0.015")  # 0.1M * $0.10 + 0.01M * $0.50


def test_worst_case_uses_long_context_tier_over_100k():
    cost = worst_case_cost(CFG, HAIKU, prompt_tokens=200_000, max_output_tokens=10_000)
    assert cost == Decimal("0.125")  # 0.2M * $0.50 + 0.01M * $2.50


def test_budget_allows_standard_tier_call():
    projected = worst_case_cost(CFG, HAIKU, prompt_tokens=100_000, max_output_tokens=10_000)
    left = check_budget(spent=Decimal("0.90"), projected=projected, budget=Decimal("1.00"))
    assert left == Decimal("0.085")


def test_budget_refuses_long_context_call_that_standard_prices_would_allow():
    # At standard prices this call would cost $0.025 and fit; at the real tier it costs $0.125.
    projected = worst_case_cost(CFG, HAIKU, prompt_tokens=200_000, max_output_tokens=10_000)
    with pytest.raises(BudgetExceededError, match="would be exceeded"):
        check_budget(spent=Decimal("0.90"), projected=projected, budget=Decimal("1.00"))


def test_budget_exactly_reached_is_allowed_but_not_exceeded():
    assert check_budget(spent=Decimal("0.5"), projected=Decimal("0.5"), budget=Decimal("1")) == 0
    with pytest.raises(BudgetExceededError):
        check_budget(spent=Decimal("0.5"), projected=Decimal("0.5001"), budget=Decimal("1"))


def test_zero_budget_refuses_everything():
    with pytest.raises(BudgetExceededError):
        check_budget(spent=Decimal(0), projected=Decimal("0.000001"), budget=Decimal(0))
