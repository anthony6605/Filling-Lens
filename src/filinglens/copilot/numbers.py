"""The numbers route: fixed, parameterized queries over gold.fct_financials.

The LLM never writes SQL and never computes a number. The router picks metric *names* (the
same names as the dbt semantic layer, see transform/models/marts/fct_financials.yml); this
module turns them into facts with ids like `f:MSFT:operating_margin:FY2026`, which the answer
must cite. Year-over-year changes come from the gold table; the change across a multi-year
window is a subtraction done here, in code.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import psycopg

from filinglens.copilot.scope import Company

log = logging.getLogger(__name__)

Kind = Literal["usd", "ratio"]


@dataclass(frozen=True)
class Metric:
    name: str
    label: str
    kind: Kind
    yoy_column: str | None = None  # the gold column holding its year-over-year change
    yoy_label: str | None = None


# Same names as the semantic layer's metrics (a unit test keeps them in sync).
METRICS: dict[str, Metric] = {
    m.name: m
    for m in (
        Metric("revenue", "Revenue", "usd", "revenue_growth_yoy", "Revenue growth vs prior year"),
        Metric("gross_profit", "Gross profit", "usd"),
        Metric("operating_income", "Operating income", "usd"),
        Metric("net_income", "Net income", "usd", "net_income_growth_yoy",
               "Net income growth vs prior year"),
        Metric("gross_margin", "Gross margin", "ratio", "gross_margin_change_pp",
               "Gross margin change vs prior year"),
        Metric("operating_margin", "Operating margin", "ratio", "operating_margin_change_pp",
               "Operating margin change vs prior year"),
        Metric("net_margin", "Net margin", "ratio", "net_margin_change_pp",
               "Net margin change vs prior year"),
        Metric("revenue_growth_yoy", "Revenue growth vs prior year", "ratio"),
    )
}  # fmt: skip
METRIC_DEFINITIONS = {
    "revenue": "total revenue (net revenue for banks)",
    "gross_profit": "revenue minus cost of revenue (reported, or net sales minus cost of sales)",
    "operating_income": "operating income as reported (banks and some others don't report it)",
    "net_income": "net income attributable to the company",
    "gross_margin": "gross profit / revenue",
    "operating_margin": "operating income / revenue",
    "net_margin": "net income / revenue",
    "revenue_growth_yoy": "revenue growth versus the prior fiscal year",
}
DEFAULT_YEARS = 1
MAX_YEARS = 10

Unit = Literal["USD", "percent", "points"]


@dataclass(frozen=True)
class NumberFact:
    ref: str  # f:MSFT:operating_margin:FY2026
    ticker: str
    company: str
    metric: str
    label: str
    fiscal_year: int  # the (last) fiscal year the value describes
    value: Decimal  # USD, or percent (46.78), or percentage points (1.16)
    unit: Unit
    display: str
    period: str  # "FY2026 (2025-07-01 to 2026-06-30)" or "FY2024 to FY2026"
    accession_no: str | None = None
    concept: str | None = None
    sec_url: str | None = None


# ----------------------------------------------------------------------------- formatting
def _fmt_usd(v: Decimal) -> str:
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= Decimal("1e9"):
        return (
            f"{sign}${a / Decimal('1e6'):,.0f} million ({sign}${a / Decimal('1e9'):,.1f} billion)"
        )
    if a >= Decimal("1e6"):
        return f"{sign}${a / Decimal('1e6'):,.1f} million"
    return f"{sign}${a:,.0f}"


def format_value(value: Decimal, unit: Unit) -> str:
    if unit == "USD":
        return _fmt_usd(value)
    if unit == "percent":
        return f"{value:.1f}%"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f} percentage points"


def filing_index_url(cik: str, accession_no: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no.replace('-', '')}/"


# ----------------------------------------------------------------------------- queries
_ROWS_SQL = """
SELECT DISTINCT ON (f.fiscal_year)
       f.cik, f.ticker, f.company_name, f.fiscal_year, f.period_start, f.period_end,
       f.revenue, f.gross_profit, f.operating_income, f.net_income,
       f.gross_margin, f.operating_margin, f.net_margin, f.revenue_growth_yoy,
       f.net_income_growth_yoy, f.gross_margin_change_pp, f.operating_margin_change_pp,
       f.net_margin_change_pp, f.lineage
FROM gold.fct_financials f
JOIN silver.companies c ON c.cik = f.cik
WHERE f.cik = ANY(%(ciks)s) AND f.fiscal_period = 'FY'
ORDER BY f.fiscal_year DESC, (c.role = 'current') DESC
"""


def _as_unit(metric: Metric, raw: Decimal) -> tuple[Decimal, Unit]:
    if metric.kind == "usd":
        return raw, "USD"
    return raw * 100, "percent"


def _source(row: dict, metric_name: str) -> tuple[str | None, str | None]:
    base = {
        "gross_margin": "gross_profit", "operating_margin": "operating_income",
        "net_margin": "net_income", "revenue_growth_yoy": "revenue",
    }.get(metric_name, metric_name)  # fmt: skip
    lineage = row.get("lineage") or {}
    src = lineage.get(base) or lineage.get("cost_of_revenue" if base == "gross_profit" else "")
    if not src:
        return None, None
    return src.get("accession_no"), src.get("concept")


def fetch_numbers(
    conn: psycopg.Connection,
    companies: Sequence[Company],
    metrics: Iterable[str],
    *,
    fiscal_years: Sequence[int] = (),
    last_n_years: int | None = None,
) -> list[NumberFact]:
    """Facts for each company x metric x fiscal year. Years: the ones named, else the latest
    `last_n_years` (default 1). Unknown metric names are ignored; missing values are skipped
    (a company that doesn't report a metric simply has no fact for it)."""
    wanted = [METRICS[m] for m in dict.fromkeys(metrics) if m in METRICS]
    n_years = min(max(last_n_years or DEFAULT_YEARS, 1), MAX_YEARS)
    facts: list[NumberFact] = []
    for company in companies:
        try:
            rows = conn.execute(_ROWS_SQL, {"ciks": list(company.ciks)}).fetchall()
        except psycopg.errors.UndefinedTable:
            # gold isn't built yet (fresh install before the first xbrl_refresh run)
            log.warning("gold.fct_financials does not exist yet; run `filinglens dbt build`")
            return []
        if fiscal_years:
            rows = [r for r in rows if r["fiscal_year"] in set(fiscal_years)]
        else:
            rows = rows[:n_years]
        rows = sorted(rows, key=lambda r: r["fiscal_year"])
        for metric in wanted:
            series: list[tuple[dict, Decimal]] = []
            for r in rows:
                raw = r[metric.name]
                if raw is None:
                    continue
                value, unit = _as_unit(metric, Decimal(raw))
                acc, concept = _source(r, metric.name)
                series.append((r, value))
                facts.append(
                    NumberFact(
                        ref=f"f:{company.ticker}:{metric.name}:FY{r['fiscal_year']}",
                        ticker=company.ticker,
                        company=r["company_name"] or company.name,
                        metric=metric.name,
                        label=metric.label,
                        fiscal_year=r["fiscal_year"],
                        value=value,
                        unit=unit,
                        display=format_value(value, unit),
                        period=f"FY{r['fiscal_year']} ({r['period_start']} to {r['period_end']})",
                        accession_no=acc,
                        concept=concept,
                        sec_url=filing_index_url(r["cik"], acc) if acc else None,
                    )
                )
                if metric.yoy_column and r[metric.yoy_column] is not None:
                    yoy = Decimal(r[metric.yoy_column])
                    yoy_value, yoy_unit = (
                        (yoy, "points") if metric.kind == "ratio" else (yoy * 100, "percent")
                    )
                    facts.append(
                        NumberFact(
                            ref=f"f:{company.ticker}:{metric.name}_yoy:FY{r['fiscal_year']}",
                            ticker=company.ticker,
                            company=r["company_name"] or company.name,
                            metric=f"{metric.name}_yoy",
                            label=metric.yoy_label or f"{metric.label} change",
                            fiscal_year=r["fiscal_year"],
                            value=yoy_value,
                            unit=yoy_unit,
                            display=format_value(yoy_value, yoy_unit),
                            period=f"FY{r['fiscal_year'] - 1} to FY{r['fiscal_year']}",
                            accession_no=acc,
                            concept=concept,
                            sec_url=filing_index_url(r["cik"], acc) if acc else None,
                        )
                    )
            # change across the whole window (with 2 years the YoY fact already covers it)
            if len(series) >= 3 and metric.name != "revenue_growth_yoy":
                (first, v0), (last, v1) = series[0], series[-1]
                if metric.kind == "ratio":
                    change, unit = v1 - v0, "points"
                elif v0 > 0:
                    change, unit = (v1 - v0) / v0 * 100, "percent"
                else:
                    continue
                fy0, fy1 = first["fiscal_year"], last["fiscal_year"]
                facts.append(
                    NumberFact(
                        ref=f"f:{company.ticker}:{metric.name}_change:FY{fy0}-FY{fy1}",
                        ticker=company.ticker,
                        company=last["company_name"] or company.name,
                        metric=f"{metric.name}_change",
                        label=f"{metric.label} change, FY{fy0} to FY{fy1}",
                        fiscal_year=fy1,
                        value=change,
                        unit=unit,
                        display=format_value(change, unit),
                        period=f"FY{fy0} to FY{fy1}",
                    )
                )
    return facts


def build_numbers_context(facts: Sequence[NumberFact]) -> str:
    if not facts:
        return ""
    lines = ["<numbers>"]
    for f in facts:
        lines.append(
            f'<fact id="{f.ref}" company="{f.company} ({f.ticker})" metric="{f.label}"'
            f' period="{f.period}">{f.display}</fact>'
        )
    lines.append("</numbers>")
    return "\n".join(lines)
