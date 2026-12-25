"""Big year-over-year moves in key numbers, from gold.fct_financials (build plan 9.2).

Flags, for a filing's fiscal year versus the prior year:
- a gross, operating or net margin change of at least `margin_move_pp` percentage points;
- a change in the revenue growth rate of at least `growth_move_pp` percentage points (e.g.
  growth slowing from 25% to 12%).

Every move comes with the facts behind it (the same NumberFact objects and ids the copilot
uses), so the explain step can cite them and the guard can check every number. The growth
change is a subtraction done here, in code, never by the LLM.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

import psycopg

from filinglens.copilot.numbers import NumberFact, fetch_numbers, format_value
from filinglens.copilot.scope import Company

MARGINS = ("gross_margin", "operating_margin", "net_margin")


@dataclass(frozen=True)
class NumberMove:
    metric: str
    label: str
    fiscal_year: int
    value: Decimal  # percent
    prior_value: Decimal  # percent
    change: Decimal  # percentage points
    threshold: Decimal
    facts: list[NumberFact] = field(default_factory=list)

    @property
    def fact_refs(self) -> list[str]:
        return [f.ref for f in self.facts]


def find_moves(
    facts: list[NumberFact],
    ticker: str,
    fiscal_year: int,
    *,
    margin_pp: float = 2.0,
    growth_pp: float = 10.0,
) -> list[NumberMove]:
    """Moves from facts already fetched for fiscal years `fiscal_year - 1` and `fiscal_year`."""
    by_ref = {f.ref: f for f in facts}
    fy, prev = fiscal_year, fiscal_year - 1
    moves: list[NumberMove] = []
    for m in MARGINS:
        cur = by_ref.get(f"f:{ticker}:{m}:FY{fy}")
        old = by_ref.get(f"f:{ticker}:{m}:FY{prev}")
        yoy = by_ref.get(f"f:{ticker}:{m}_yoy:FY{fy}")
        if not (cur and old and yoy) or abs(yoy.value) < Decimal(str(margin_pp)):
            continue
        moves.append(
            NumberMove(m, cur.label, fy, cur.value, old.value, yoy.value,
                       Decimal(str(margin_pp)), [old, cur, yoy])
        )  # fmt: skip
    g1 = by_ref.get(f"f:{ticker}:revenue_growth_yoy:FY{fy}")
    g0 = by_ref.get(f"f:{ticker}:revenue_growth_yoy:FY{prev}")
    if g1 and g0:
        change = g1.value - g0.value
        if abs(change) >= Decimal(str(growth_pp)):
            delta = NumberFact(
                ref=f"f:{ticker}:revenue_growth_change:FY{prev}-FY{fy}",
                ticker=ticker,
                company=g1.company,
                metric="revenue_growth_change",
                label="Change in revenue growth rate",
                fiscal_year=fy,
                value=change,
                unit="points",
                display=format_value(change, "points"),
                period=f"FY{prev} to FY{fy}",
            )
            moves.append(
                NumberMove("revenue_growth_yoy", g1.label, fy, g1.value, g0.value, change,
                           Decimal(str(growth_pp)), [g0, g1, delta])
            )  # fmt: skip
    return moves


def fetch_moves(
    conn: psycopg.Connection,
    company: Company,
    fiscal_year: int,
    *,
    margin_pp: float = 2.0,
    growth_pp: float = 10.0,
) -> list[NumberMove]:
    facts = fetch_numbers(
        conn, [company], [*MARGINS, "revenue_growth_yoy"],
        fiscal_years=[fiscal_year - 1, fiscal_year],
    )  # fmt: skip
    return find_moves(facts, company.ticker, fiscal_year, margin_pp=margin_pp, growth_pp=growth_pp)
