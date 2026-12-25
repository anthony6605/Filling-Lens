"""Model prices from config/llm.yaml and the cost of one request.

Costs are `Decimal` USD. Some models have a long-context tier: when a request's prompt
(input + cache writes + cache reads) is over the threshold, the whole request, output
included, is billed at the higher prices.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from filinglens.config import load_yaml

_PER_MILLION = Decimal(1_000_000)


class PriceTier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    cache_write: Decimal = Field(ge=0)
    cache_read: Decimal = Field(ge=0)


class LongContextTier(PriceTier):
    above_prompt_tokens: int = Field(gt=0)


class ModelPricing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    standard: PriceTier
    long_context: LongContextTier | None = None

    def tier_for(self, prompt_tokens: int) -> PriceTier:
        lc = self.long_context
        if lc is not None and prompt_tokens > lc.above_prompt_tokens:
            return lc
        return self.standard


class TaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    prompt_version: str
    effort: str | None = None  # low | medium | high | xhigh | max
    max_tokens: int = Field(default=4000, gt=0)
    # "disabled" turns thinking off (Haiku 5.5 allows it at effort high or below); None keeps
    # the model's default (adaptive).
    thinking: Literal["disabled"] | None = None


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: dict[str, TaskConfig]
    prices: dict[str, ModelPricing]
    batch_price_factor: Decimal = Field(gt=0, le=1)

    def model_post_init(self, _: object) -> None:
        missing = {t.model for t in self.tasks.values()} - set(self.prices)
        if missing:
            raise ValueError(f"No prices in llm.yaml for: {sorted(missing)}")

    def pricing(self, model: str) -> ModelPricing:
        try:
            return self.prices[model]
        except KeyError:
            raise KeyError(f"No price for model {model!r} in config/llm.yaml") from None


@dataclass(frozen=True)
class Usage:
    """Token counts as reported in the API response's `usage` block."""

    input_tokens: int = 0  # uncached input
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        """Prompt length as the pricing rules count it."""
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens


def request_cost(config: LlmConfig, model: str, usage: Usage, *, batch: bool = False) -> Decimal:
    tier = config.pricing(model).tier_for(usage.prompt_tokens)
    cost = (
        usage.input_tokens * tier.input
        + usage.output_tokens * tier.output
        + usage.cache_creation_input_tokens * tier.cache_write
        + usage.cache_read_input_tokens * tier.cache_read
    ) / _PER_MILLION
    if batch:
        cost *= config.batch_price_factor
    return cost


def load_llm_config(config_dir: Path | None = None) -> LlmConfig:
    return LlmConfig.model_validate(load_yaml("llm.yaml", config_dir))


@lru_cache
def get_llm_config() -> LlmConfig:
    return load_llm_config()
