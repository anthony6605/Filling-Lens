from decimal import Decimal

import pytest
from pydantic import ValidationError

from filinglens.config import REPO_ROOT
from filinglens.llm.pricing import LlmConfig, Usage, load_llm_config, request_cost

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-6"


@pytest.fixture(scope="module")
def cfg() -> LlmConfig:
    return load_llm_config(REPO_ROOT / "config")


def test_config_models(cfg):
    assert cfg.tasks["answer"].model == SONNET
    assert cfg.tasks["explain_changes"].model == SONNET
    assert {cfg.tasks[t].model for t in ("route", "extract_risks", "judge")} == {HAIKU}
    assert "claude-sonnet-5-5" not in cfg.prices


def test_haiku_standard_tier_up_to_100k(cfg):
    # exactly 100,000 prompt tokens is still "up to 100,000": $0.10 in / $0.50 out
    cost = request_cost(cfg, HAIKU, Usage(input_tokens=100_000, output_tokens=10_000))
    assert cost == Decimal("0.010") + Decimal("0.005")


def test_haiku_long_context_tier_over_100k(cfg):
    # 100,001 prompt tokens: the WHOLE request, output included, at $0.50 / $2.50
    cost = request_cost(cfg, HAIKU, Usage(input_tokens=100_001, output_tokens=10_000))
    assert cost == Decimal("100001") * Decimal("0.50") / 1_000_000 + Decimal("0.025")


def test_haiku_threshold_counts_cache_reads_and_writes(cfg):
    # 60k uncached + 30k cache write + 20k cache read = 110k prompt -> long-context tier
    usage = Usage(
        input_tokens=60_000,
        output_tokens=1_000,
        cache_creation_input_tokens=30_000,
        cache_read_input_tokens=20_000,
    )
    assert usage.prompt_tokens == 110_000
    expected = (
        Decimal(60_000) * Decimal("0.50")
        + Decimal(1_000) * Decimal("2.50")
        + Decimal(30_000) * Decimal("0.625")
        + Decimal(20_000) * Decimal("0.05")
    ) / 1_000_000
    assert request_cost(cfg, HAIKU, usage) == expected


def test_batch_discount_stacks_on_both_haiku_tiers(cfg):
    for n in (50_000, 150_000):
        usage = Usage(input_tokens=n, output_tokens=2_000)
        assert request_cost(cfg, HAIKU, usage, batch=True) == request_cost(cfg, HAIKU, usage) / 2


def test_sonnet_has_one_tier(cfg):
    small = request_cost(cfg, SONNET, Usage(input_tokens=1_000_000))
    big = request_cost(cfg, SONNET, Usage(input_tokens=500_000, output_tokens=100_000))
    assert small == Decimal("2.00")
    assert big == Decimal("1.00") + Decimal("1.00")


def test_unknown_model_raises(cfg):
    with pytest.raises(KeyError, match="No price"):
        request_cost(cfg, "claude-unknown", Usage(input_tokens=1))


def test_config_rejects_task_model_without_price():
    with pytest.raises(ValidationError, match="No prices"):
        LlmConfig.model_validate(
            {
                "tasks": {"route": {"model": "m-1", "prompt_version": "v1"}},
                "prices": {},
                "batch_price_factor": 0.5,
            }
        )


def test_long_context_tier_needs_threshold():
    tier = {"input": 1, "output": 1, "cache_write": 1, "cache_read": 1}
    with pytest.raises(ValidationError):
        LlmConfig.model_validate(
            {
                "tasks": {},
                "prices": {"m": {"standard": tier, "long_context": tier}},
                "batch_price_factor": 0.5,
            }
        )
