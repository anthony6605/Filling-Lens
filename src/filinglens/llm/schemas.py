"""Schemas for structured LLM output.

Each schema exists twice on purpose:
- a JSON schema sent as `output_config.format`, so the API constrains the reply's shape. The
  API's schema subset has no length limits (maxItems, maxLength) and every object needs
  `additionalProperties: false`;
- a pydantic model that validates the parsed reply, including the rules the JSON schema
  cannot express (summary length, non-empty evidence). The audit step validates every stored
  extraction with the same model before anything is published.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

RISK_CATEGORIES: tuple[str, ...] = (
    "macro", "competition", "regulatory", "legal", "supply_chain",
    "cyber", "financial", "operational", "esg", "other",
)  # fmt: skip
RiskCategory = Literal[
    "macro", "competition", "regulatory", "legal", "supply_chain",
    "cyber", "financial", "operational", "esg", "other",
]  # fmt: skip
# The prompt asks for at most 40 words; the check allows some slack, so a 41-word summary
# doesn't block a whole filing (D-048).
MAX_SUMMARY_WORDS = 50
MAX_TITLE_CHARS = 300


class RiskFactor(BaseModel):
    """One risk factor as stored (chunk_ids are silver/audit chunk ids)."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=MAX_TITLE_CHARS)
    category: RiskCategory
    summary: str = Field(min_length=10)
    chunk_ids: list[int] = Field(min_length=1)

    @field_validator("title", "summary")
    @classmethod
    def _strip(cls, v: str) -> str:
        return " ".join(v.split())

    @field_validator("summary")
    @classmethod
    def _max_words(cls, v: str) -> str:
        n = len(v.split())
        if n > MAX_SUMMARY_WORDS:
            raise ValueError(f"summary has {n} words (max {MAX_SUMMARY_WORDS})")
        return v


class RiskExtraction(BaseModel):
    """The model's reply. Its chunk ids are the local ids shown in the prompt (1..n)."""

    model_config = ConfigDict(extra="forbid")

    risks: list[RiskFactor]


RISK_EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "category": {"type": "string", "enum": list(RISK_CATEGORIES)},
                    "summary": {"type": "string"},
                    "chunk_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["title", "category", "summary", "chunk_ids"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["risks"],
    "additionalProperties": False,
}
