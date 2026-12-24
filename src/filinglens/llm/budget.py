"""Monthly LLM budget check.

Before every Claude call, the client asks `ensure_within_budget`: month-to-date spend from
`ops.llm_calls` plus the *worst-case* cost of the next request (its prompt and `max_tokens`
of output, priced at the tier that prompt length falls in) must not exceed
LLM_MONTHLY_BUDGET_USD. Months are calendar months in UTC.
"""

from __future__ import annotations

from decimal import Decimal

import psycopg

from filinglens.llm.pricing import LlmConfig, Usage, get_llm_config, request_cost


class BudgetExceededError(RuntimeError):
    pass


def month_to_date_spend(conn: psycopg.Connection) -> Decimal:
    row = conn.execute(
        """
        SELECT coalesce(sum(cost_usd), 0) AS spent
        FROM ops.llm_calls
        WHERE ts >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
        """
    ).fetchone()
    value = row["spent"] if isinstance(row, dict) else row[0]
    return Decimal(value)


def worst_case_cost(
    config: LlmConfig,
    model: str,
    *,
    prompt_tokens: int,
    max_output_tokens: int,
    batch: bool = False,
) -> Decimal:
    """Upper bound for one request: all prompt tokens priced as uncached input."""
    usage = Usage(input_tokens=prompt_tokens, output_tokens=max_output_tokens)
    return request_cost(config, model, usage, batch=batch)


def check_budget(*, spent: Decimal, projected: Decimal, budget: Decimal) -> Decimal:
    """Raise if spent + projected would exceed the budget. Returns what is left after it."""
    remaining = budget - spent - projected
    if remaining < 0:
        raise BudgetExceededError(
            f"LLM budget would be exceeded: spent ${spent:.4f} this month, next call up to "
            f"${projected:.4f}, budget ${budget:.2f}"
        )
    return remaining


def ensure_within_budget(
    conn: psycopg.Connection,
    *,
    model: str,
    prompt_tokens: int,
    max_output_tokens: int,
    budget_usd: float | Decimal,
    batch: bool = False,
    config: LlmConfig | None = None,
) -> Decimal:
    config = config or get_llm_config()
    projected = worst_case_cost(
        config,
        model,
        prompt_tokens=prompt_tokens,
        max_output_tokens=max_output_tokens,
        batch=batch,
    )
    return check_budget(
        spent=month_to_date_spend(conn), projected=projected, budget=Decimal(str(budget_usd))
    )
