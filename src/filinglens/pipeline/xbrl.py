"""XBRL facts -> ref.fiscal_calendar + silver.financial_facts.

Three rules from the plan's "known gotchas":

1. Fiscal years differ (Apple ends in late September, Microsoft in June, Walmart in January,
   J&J on the Sunday nearest December 31). The calendar is built from the periods each company
   actually reported: the period end of every 10-K is a fiscal-year end, the period end of
   every 10-Q is a quarter end. A fiscal year is named for the calendar year it ends in, except
   that a year ending January 1-7 belongs to the year before (see `fiscal_year_for`).
2. The SEC's own `fy`/`fp` fields describe the *filing* a value came from, not the value's
   period (a FY2025 10-K repeats FY2023 numbers as comparatives, all tagged fy=2025). Labels
   are derived from the period dates only.
3. The same value appears in every later filing that repeats it. Facts are deduplicated on
   (cik, concept, unit, period_start, period_end), keeping the most recently filed value, so
   a restatement wins over the original.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

import psycopg

from filinglens.edgar.client import EdgarClient
from filinglens.edgar.submissions import fiscal_year_for
from filinglens.edgar.xbrl import RawFact, fetch_companyfacts, iter_facts
from filinglens.pipeline.ingest import StepResult

log = logging.getLogger(__name__)

YEAR_DAYS = (350, 380)  # a 52- or 53-week year, or a calendar year
QUARTER_DAYS = (80, 100)  # a 13- or 14-week quarter, or a calendar quarter
_DAYS_PER_QUARTER = 91.3


@dataclass(frozen=True)
class FiscalPeriod:
    cik: str
    fiscal_year: int
    fiscal_period: str  # FY, Q1, Q2, Q3
    period_start: date
    period_end: date


def _is_year(days: int | None) -> bool:
    return days is not None and YEAR_DAYS[0] <= days <= YEAR_DAYS[1]


def _is_quarter(days: int | None) -> bool:
    return days is not None and QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]


def fiscal_year_from_fye(d: date, fiscal_year_end: str) -> int:
    """Fiscal year of a date from the company's nominal year end ("MMDD"), for dates outside
    the reported calendar. A 52/53-week year can end up to a week after the nominal day."""
    mm, dd = int(fiscal_year_end[:2]), int(fiscal_year_end[2:])
    dd = min(dd, 28) if mm == 2 else dd

    def nominal(year: int) -> date:
        return date(year, mm, dd)

    end = nominal(d.year)
    if d > end + timedelta(days=7):
        end = nominal(d.year + 1)
    return fiscal_year_for(end)


class FiscalCalendar:
    """The reported fiscal periods of one company, plus the rules to label any date."""

    def __init__(
        self, cik: str, periods: Iterable[FiscalPeriod], fiscal_year_end: str | None = None
    ):
        self.cik = cik
        self.periods = sorted(periods, key=lambda p: (p.period_end, p.fiscal_period != "FY"))
        self.fiscal_year_end = fiscal_year_end
        self.year_ends = [p for p in self.periods if p.fiscal_period == "FY"]
        self._by_end: dict[date, list[FiscalPeriod]] = defaultdict(list)
        for p in self.periods:
            self._by_end[p.period_end].append(p)

    # -------------------------------------------------------------- building
    @classmethod
    def from_facts(
        cls, cik: str, facts: Iterable[RawFact], fiscal_year_end: str | None = None
    ) -> FiscalCalendar:
        # The period a filing covers = the latest end date of a full-length duration fact in it.
        annual_end: dict[str, date] = {}
        quarter_end: dict[str, date] = {}
        starts: dict[date, Counter[date]] = defaultdict(Counter)
        for f in facts:
            if f.period_start is None or not f.concept.startswith("us-gaap:"):
                continue
            days = f.days
            if f.form.startswith("10-K") and not f.form.startswith("10-KT") and _is_year(days):
                prev = annual_end.get(f.accession_no)
                annual_end[f.accession_no] = max(prev, f.period_end) if prev else f.period_end
            elif f.form.startswith("10-Q") and _is_quarter(days):
                prev = quarter_end.get(f.accession_no)
                quarter_end[f.accession_no] = max(prev, f.period_end) if prev else f.period_end
            if _is_year(days) or _is_quarter(days):
                starts[f.period_end][f.period_start] += 1

        def start_for(end: date, length: tuple[int, int], fallback: date) -> date:
            for s, _ in starts[end].most_common():
                if length[0] <= (end - s).days + 1 <= length[1]:
                    return s
            return fallback

        year_ends = sorted(set(annual_end.values()))
        periods: list[FiscalPeriod] = []
        labels: dict[date, int] = {}
        for i, end in enumerate(year_ends):
            fy = fiscal_year_for(end)
            if fy in labels.values():
                log.warning(
                    "CIK %s: two fiscal-year ends label as FY%s; keeping the later", cik, fy
                )
                periods = [p for p in periods if p.fiscal_year != fy]
            labels[end] = fy
            prev = year_ends[i - 1] if i else None
            fallback = prev + timedelta(days=1) if prev else end - timedelta(days=364)
            periods.append(FiscalPeriod(cik, fy, "FY", start_for(end, YEAR_DAYS, fallback), end))

        for end in sorted(set(quarter_end.values()) - set(year_ends)):
            before = [e for e in year_ends if e < end]
            after = [e for e in year_ends if e > end and (e - end).days < YEAR_DAYS[1]]
            if before:
                n = round((end - before[-1]).days / _DAYS_PER_QUARTER)
            elif after:
                n = 4 - round((after[0] - end).days / _DAYS_PER_QUARTER)
            else:
                continue
            if not 1 <= n <= 3:
                continue
            fy = labels[after[0]] if after else labels[before[-1]] + 1
            prev_q = max(
                [p.period_end for p in periods if p.period_end < end] or [end - timedelta(91)]
            )
            start = start_for(end, QUARTER_DAYS, prev_q + timedelta(days=1))
            periods.append(FiscalPeriod(cik, fy, f"Q{n}", start, end))
        return cls(cik, periods, fiscal_year_end)

    # -------------------------------------------------------------- labelling
    def fiscal_year_of(self, d: date) -> int | None:
        """The fiscal year a date falls in."""
        ends = self.year_ends
        for p in ends:  # the first reported year end on or after d, less than a year away
            if p.period_end >= d:
                if (p.period_end - d).days < YEAR_DAYS[1]:
                    return p.fiscal_year
                break  # d falls in a year the calendar doesn't have
        if ends and d > ends[-1].period_end:
            # after the last 10-K: count whole years, with a week of 52/53-week slack
            days = (d - ends[-1].period_end).days
            return ends[-1].fiscal_year + max(1, -(-(days - 7) // 365))
        if self.fiscal_year_end:
            return fiscal_year_from_fye(d, self.fiscal_year_end)
        return None

    def label(self, period_start: date | None, period_end: date) -> tuple[int | None, str | None]:
        """(fiscal_year, fiscal_period) for a fact. fiscal_period is FY, Q1-Q4, or None for
        other lengths (year-to-date, trailing) and for dates outside the reported calendar."""
        fy = self.fiscal_year_of(period_end)
        matches = self._by_end.get(period_end, [])
        if period_start is None:  # instant: a balance at the end of a reported period
            return fy, (matches[0].fiscal_period if matches else None)
        days = (period_end - period_start).days + 1
        if _is_year(days):
            exact = [m for m in matches if m.fiscal_period == "FY"]
            return (exact[0].fiscal_year, "FY") if exact else (fy, None)
        if _is_quarter(days):
            if not matches:
                return fy, None
            m = matches[0]
            return m.fiscal_year, ("Q4" if m.fiscal_period == "FY" else m.fiscal_period)
        return fy, None


def dedupe(facts: Iterable[RawFact]) -> list[RawFact]:
    """Keep one value per (concept, unit, period): the most recently filed one."""
    best: dict[tuple, RawFact] = {}
    for f in facts:
        key = (f.cik, f.concept, f.unit, f.period_start, f.period_end)
        cur = best.get(key)
        if cur is None or (f.filed_at, f.accession_no) > (cur.filed_at, cur.accession_no):
            best[key] = f
    return list(best.values())


# ----------------------------------------------------------------------------- loading
def load_company(
    conn: psycopg.Connection, cik: str, data: dict, fiscal_year_end: str | None
) -> tuple[int, int, int]:
    """Replace one company's calendar and facts (the JSON holds its full history).
    Returns (raw facts, facts loaded, calendar periods)."""
    raw = list(iter_facts(data, cik))
    cal = FiscalCalendar.from_facts(cik, raw, fiscal_year_end)
    facts = dedupe(raw)
    with conn.transaction():
        conn.execute("DELETE FROM ref.fiscal_calendar WHERE cik = %s", (cik,))
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ref.fiscal_calendar (cik, fiscal_year, fiscal_period, period_start,"
                " period_end) VALUES (%s, %s, %s, %s, %s)",
                [
                    (p.cik, p.fiscal_year, p.fiscal_period, p.period_start, p.period_end)
                    for p in cal.periods
                ],
            )
        conn.execute("DELETE FROM silver.financial_facts WHERE cik = %s", (cik,))
        with (
            conn.cursor() as cur,
            cur.copy(
                "COPY silver.financial_facts (cik, concept, unit, value, period_start, period_end,"
                " is_instant, fiscal_year, fiscal_period, accession_no, filed_at, form) FROM STDIN"
            ) as copy,
        ):
            for f in facts:
                fy, fp = cal.label(f.period_start, f.period_end)
                copy.write_row(
                    (
                        f.cik, f.concept, f.unit, f.value, f.period_start, f.period_end,
                        f.is_instant, fy, fp, f.accession_no, f.filed_at, f.form,
                    )
                )  # fmt: skip
    return len(raw), len(facts), len(cal.periods)


def refresh_xbrl(conn: psycopg.Connection, client: EdgarClient) -> StepResult:
    """Download today's company facts for every company CIK and reload them."""
    companies = conn.execute(
        "SELECT cik, ticker, fiscal_year_end FROM silver.companies ORDER BY ticker, role"
    ).fetchall()
    result = StepResult()
    per_company: dict[str, dict] = {}
    for c in companies:
        try:
            fetched = fetch_companyfacts(client, c["cik"])
        except Exception as e:  # one company failing must not block the others
            log.error("companyfacts for %s (%s) failed: %s", c["ticker"], c["cik"], e)
            result.rows_rejected += 1
            per_company[c["cik"]] = {"ticker": c["ticker"], "error": type(e).__name__}
            continue
        raw, loaded, periods = load_company(conn, c["cik"], fetched.json(), c["fiscal_year_end"])
        result.rows_in += raw
        result.rows_out += loaded
        per_company[c["cik"]] = {
            "ticker": c["ticker"], "raw": raw, "loaded": loaded, "periods": periods,
            "cached": fetched.from_cache,
        }  # fmt: skip
        log.info(
            "%s %s: %d facts (%d raw), %d periods", c["ticker"], c["cik"], loaded, raw, periods
        )
    result.detail = {"companies": per_company}
    return result
