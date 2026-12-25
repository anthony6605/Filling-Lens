"""The numbers route: fixed, parameterized queries over gold.fct_financials.

The LLM never writes SQL and never computes a number. The router picks metric *names* (the
same names as the dbt semantic layer, see transform/models/marts/fct_financials.yml); this
module turns them into facts with ids like `f:MSFT:operating_margin:FY2026`, which the answer
must cite. Year-over-year changes come from the gold table; the change across a multi-year
window is a subtraction done here, in code.

Quarterly figures (fiscal Q1 to Q3, from the 10-Qs) get ids like `f:MSFT:revenue:FY2027Q1`;
their "year-over-year" change is against the same quarter a year earlier. Risk-factor counts
come from gold.fct_risk_profile (one row per 10-K).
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

Kind = Literal["usd", "ratio", "count"]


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
        Metric("risk_count", "Risk factors in the 10-K", "count"),
        Metric("new_risk_count", "New risk factors versus the previous 10-K", "count"),
        Metric("removed_risk_count", "Risk factors removed versus the previous 10-K", "count"),
    )
}  # fmt: skip
RISK_METRICS = ("risk_count", "new_risk_count", "removed_risk_count")
QUARTERS = ("Q1", "Q2", "Q3")
METRIC_DEFINITIONS = {
    "revenue": "total revenue (net revenue for banks)",
    "gross_profit": "revenue minus cost of revenue (reported, or net sales minus cost of sales)",
    "operating_income": "operating income as reported (banks and some others don't report it)",
    "net_income": "net income attributable to the company",
    "gross_margin": "gross profit / revenue",
    "operating_margin": "operating income / revenue",
    "net_margin": "net income / revenue",
    "revenue_growth_yoy": "revenue growth versus the prior fiscal year",
    "risk_count": "number of risk factors listed in a 10-K (Item 1A)",
    "new_risk_count": "risk factors that are new versus the company's previous 10-K",
    "removed_risk_count": "risk factors dropped since the company's previous 10-K",
}
DEFAULT_YEARS = 1
MAX_YEARS = 10

Unit = Literal["USD", "percent", "points", "count"]


@dataclass(frozen=True)
class NumberFact:
    ref: str  # f:MSFT:operating_margin:FY2026 (or FY2027Q1 for a quarter)
    ticker: str
    company: str
    metric: str
    label: str
    fiscal_year: int  # the (last) fiscal year the value describes
    value: Decimal  # USD, or percent (46.78), or percentage points (1.16)
    unit: Unit
    display: str
    period: str  # "FY2026 (2025-07-01 to 2026-06-30)" or "FY2024 to FY2026"
    fiscal_period: str = "FY"  # FY, or Q1-Q3 for a quarter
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
    if unit == "count":
        return f"{value:,.0f}"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f} percentage points"


def filing_index_url(cik: str, accession_no: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no.replace('-', '')}/"


# ----------------------------------------------------------------------------- queries
_ROWS_SQL = """
SELECT DISTINCT ON (f.fiscal_year)
       f.cik, f.ticker, f.company_name, f.fiscal_year, f.fiscal_period, f.period_start,
       f.period_end,
       f.revenue, f.gross_profit, f.operating_income, f.net_income,
       f.gross_margin, f.operating_margin, f.net_margin, f.revenue_growth_yoy,
       f.net_income_growth_yoy, f.gross_margin_change_pp, f.operating_margin_change_pp,
       f.net_margin_change_pp, f.lineage
FROM gold.fct_financials f
JOIN silver.companies c ON c.cik = f.cik
WHERE f.cik = ANY(%(ciks)s) AND f.fiscal_period = %(fp)s
ORDER BY f.fiscal_year DESC, (c.role = 'current') DESC
"""
_RISK_SQL = """
SELECT r.cik, r.ticker, r.company_name, r.fiscal_year, r.accession_no,
       r.risk_count, r.new_risk_count, r.removed_risk_count, m.report_date
FROM gold.fct_risk_profile r
JOIN bronze.filing_manifest m ON m.accession_no = r.accession_no
WHERE r.cik = ANY(%(ciks)s)
ORDER BY r.fiscal_year DESC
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


def _tag(fiscal_year: int, fiscal_period: str) -> str:
    """The period part of a fact id: FY2026, or FY2027Q1 for a quarter."""
    return f"FY{fiscal_year}" + ("" if fiscal_period == "FY" else fiscal_period)


def _label(fiscal_year: int, fiscal_period: str) -> str:
    return f"FY{fiscal_year}" + ("" if fiscal_period == "FY" else f" {fiscal_period}")


def _select_rows(
    rows: list[dict], fiscal_years: Sequence[int], n: int, *, latest_first: bool = True
) -> list[dict]:
    if fiscal_years:
        return [r for r in rows if r["fiscal_year"] in set(fiscal_years)]
    return rows[:n] if latest_first else rows[-n:]


def _financial_facts(
    company: Company, rows: list[dict], wanted: Sequence[Metric]
) -> list[NumberFact]:
    """Facts for rows of one company, oldest first. Rows may be annual or quarterly."""
    facts: list[NumberFact] = []
    for metric in wanted:
        series: list[tuple[dict, Decimal]] = []
        for r in rows:
            raw = r[metric.name]
            if raw is None:
                continue
            fy, fp = r["fiscal_year"], r["fiscal_period"]
            value, unit = _as_unit(metric, Decimal(raw))
            acc, concept = _source(r, metric.name)
            url = filing_index_url(r["cik"], acc) if acc else None
            name = r["company_name"] or company.name
            series.append((r, value))
            facts.append(
                NumberFact(
                    ref=f"f:{company.ticker}:{metric.name}:{_tag(fy, fp)}",
                    ticker=company.ticker, company=name, metric=metric.name,
                    label=metric.label, fiscal_year=fy, value=value, unit=unit,
                    display=format_value(value, unit),
                    period=f"{_label(fy, fp)} ({r['period_start']} to {r['period_end']})",
                    fiscal_period=fp, accession_no=acc, concept=concept, sec_url=url,
                )
            )  # fmt: skip
            if metric.yoy_column and r[metric.yoy_column] is not None:
                yoy = Decimal(r[metric.yoy_column])
                yoy_value, yoy_unit = (
                    (yoy, "points") if metric.kind == "ratio" else (yoy * 100, "percent")
                )
                label = metric.yoy_label or f"{metric.label} change"
                if fp != "FY":
                    label = label.replace("prior year", "the same quarter a year earlier")
                facts.append(
                    NumberFact(
                        ref=f"f:{company.ticker}:{metric.name}_yoy:{_tag(fy, fp)}",
                        ticker=company.ticker, company=name, metric=f"{metric.name}_yoy",
                        label=label, fiscal_year=fy, value=yoy_value, unit=yoy_unit,
                        display=format_value(yoy_value, yoy_unit),
                        period=f"{_label(fy - 1, fp)} to {_label(fy, fp)}",
                        fiscal_period=fp, accession_no=acc, concept=concept, sec_url=url,
                    )
                )  # fmt: skip
        # change across the whole window (with 2 years the YoY fact already covers it);
        # only between periods of the same kind (FY with FY, Q1 with Q1)
        same_kind = len({r["fiscal_period"] for r, _ in series}) == 1
        if len(series) >= 3 and same_kind and metric.name != "revenue_growth_yoy":
            (first, v0), (last, v1) = series[0], series[-1]
            if metric.kind == "ratio":
                change, unit = v1 - v0, "points"
            elif v0 > 0:
                change, unit = (v1 - v0) / v0 * 100, "percent"
            else:
                continue
            fp = last["fiscal_period"]
            fy0, fy1 = first["fiscal_year"], last["fiscal_year"]
            span = f"{_label(fy0, fp)} to {_label(fy1, fp)}"
            facts.append(
                NumberFact(
                    ref=f"f:{company.ticker}:{metric.name}_change:{_tag(fy0, fp)}-{_tag(fy1, fp)}",
                    ticker=company.ticker, company=last["company_name"] or company.name,
                    metric=f"{metric.name}_change", label=f"{metric.label} change, {span}",
                    fiscal_year=fy1, value=change, unit=unit,
                    display=format_value(change, unit), period=span, fiscal_period=fp,
                )
            )  # fmt: skip
    return facts


def _risk_facts(company: Company, rows: list[dict], wanted: Sequence[Metric]) -> list[NumberFact]:
    facts = []
    for metric in wanted:
        for r in rows:
            raw = r[metric.name]
            if raw is None:  # change counts are NULL for the oldest loaded 10-K
                continue
            value = Decimal(raw)
            fy = r["fiscal_year"]
            facts.append(
                NumberFact(
                    ref=f"f:{company.ticker}:{metric.name}:FY{fy}",
                    ticker=company.ticker, company=r["company_name"] or company.name,
                    metric=metric.name, label=metric.label, fiscal_year=fy, value=value,
                    unit="count", display=format_value(value, "count"),
                    period=f"FY{fy} 10-K (fiscal year ended {r['report_date']})",
                    accession_no=r["accession_no"],
                    sec_url=filing_index_url(r["cik"], r["accession_no"]),
                )
            )  # fmt: skip
    return facts


def fetch_numbers(
    conn: psycopg.Connection,
    companies: Sequence[Company],
    metrics: Iterable[str],
    *,
    fiscal_years: Sequence[int] = (),
    last_n_years: int | None = None,
    quarters: Sequence[str] = (),
    quarterly: bool = False,
) -> list[NumberFact]:
    """Facts for each company x metric x period. Unknown metric names are ignored; missing
    values are skipped (a company that doesn't report a metric simply has no fact for it).

    Annual (the default): the fiscal years named, else the latest `last_n_years` (default 1).
    Quarterly (`quarters` named, or `quarterly`): for each quarter named, that quarter of the
    years named, else of the latest `last_n_years` years; with no quarter named, the latest
    `last_n_years` quarters. Risk counts are per 10-K, so always annual."""
    names = [m for m in dict.fromkeys(metrics) if m in METRICS]
    financial = [METRICS[m] for m in names if m not in RISK_METRICS]
    risk = [METRICS[m] for m in names if m in RISK_METRICS]
    n = min(max(last_n_years or DEFAULT_YEARS, 1), MAX_YEARS)
    quarters = [q for q in dict.fromkeys(quarters) if q in QUARTERS]
    facts: list[NumberFact] = []
    for company in companies:
        ciks = list(company.ciks)
        try:
            if financial:
                rows: list[dict] = []
                if quarters or quarterly:
                    for fp in quarters or QUARTERS:
                        got = conn.execute(_ROWS_SQL, {"ciks": ciks, "fp": fp}).fetchall()
                        rows += _select_rows(got, fiscal_years, n) if quarters else got
                    rows.sort(key=lambda r: r["period_end"], reverse=True)
                    if not quarters:
                        rows = _select_rows(rows, fiscal_years, n)
                else:
                    got = conn.execute(_ROWS_SQL, {"ciks": ciks, "fp": "FY"}).fetchall()
                    rows = _select_rows(got, fiscal_years, n)
                rows.sort(key=lambda r: r["period_end"])
                facts += _financial_facts(company, rows, financial)
            if risk:
                got = conn.execute(_RISK_SQL, {"ciks": ciks}).fetchall()
                rows = sorted(_select_rows(got, fiscal_years, n), key=lambda r: r["fiscal_year"])
                facts += _risk_facts(company, rows, risk)
        except psycopg.errors.UndefinedTable:
            # gold isn't built yet (fresh install before the first xbrl_refresh run)
            log.warning("a gold table does not exist yet; run `filinglens dbt build`")
            return []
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
