"""Fiscal calendars, fact labels and dedupe (the plan's "known gotchas")."""

import gzip
import json
from datetime import date
from pathlib import Path

import pytest

from filinglens.edgar.xbrl import RawFact, bronze_key, iter_facts
from filinglens.pipeline.xbrl import FiscalCalendar, dedupe, fiscal_year_from_fye

FIX = Path(__file__).parents[1] / "fixtures" / "xbrl"
CIKS = {"MSFT": "0000789019", "JNJ": "0000200406", "WMT": "0000104169", "AAPL": "0000320193"}
FYE = {"MSFT": "0630", "JNJ": "0103", "WMT": "0131", "AAPL": "0925"}


def load(ticker):
    with gzip.open(FIX / f"{ticker}-companyfacts.json.gz") as f:
        data = json.load(f)
    facts = list(iter_facts(data, CIKS[ticker]))
    return facts, FiscalCalendar.from_facts(CIKS[ticker], facts, FYE[ticker])


def fy_period(cal, fy, fp="FY"):
    [p] = [p for p in cal.periods if p.fiscal_year == fy and p.fiscal_period == fp]
    return p.period_start, p.period_end


def fact(concept="us-gaap:Revenues", start="2025-07-01", end="2026-06-30", value=1, **kw):
    base = dict(
        cik="0000789019", concept=concept, unit="USD", value=value,
        period_start=date.fromisoformat(start) if start else None,
        period_end=date.fromisoformat(end), accession_no="a1", filed_at=date(2026, 7, 30),
        form="10-K",
    )  # fmt: skip
    return RawFact(**{**base, **kw})


# ----------------------------------------------------------------------------- calendars
@pytest.mark.parametrize(
    ("ticker", "fy", "start", "end"),
    [
        ("MSFT", 2026, "2025-07-01", "2026-06-30"),  # June year end
        ("AAPL", 2026, "2025-09-28", "2026-09-26"),  # last Saturday of September (52 weeks)
        ("AAPL", 2023, "2022-09-25", "2023-09-30"),  # a 53-week year
        ("WMT", 2026, "2025-02-01", "2026-01-31"),  # named for the January it ends in
        ("JNJ", 2025, "2024-12-30", "2025-12-28"),  # Sunday nearest December 31
        ("JNJ", 2022, "2022-01-03", "2023-01-01"),  # ends January 1 -> still FY2022
        ("JNJ", 2020, "2019-12-30", "2021-01-03"),  # 53 weeks, ends January 3
    ],
)
def test_fiscal_years_follow_each_company_calendar(ticker, fy, start, end):
    _, cal = load(ticker)
    assert fy_period(cal, fy) == (date.fromisoformat(start), date.fromisoformat(end))


def test_quarters_belong_to_the_fiscal_year_they_end_in():
    _, msft = load("MSFT")
    assert fy_period(msft, 2026, "Q1") == (date(2025, 7, 1), date(2025, 9, 30))
    assert fy_period(msft, 2026, "Q3") == (date(2026, 1, 1), date(2026, 3, 31))
    _, aapl = load("AAPL")
    assert fy_period(aapl, 2026, "Q1") == (date(2025, 9, 28), date(2025, 12, 27))
    _, wmt = load("WMT")  # quarters after the last 10-K still get the right year
    assert fy_period(wmt, 2027, "Q3") == (date(2026, 8, 1), date(2026, 10, 31))


def test_one_fiscal_year_label_per_year_end():
    for t in CIKS:
        _, cal = load(t)
        labels = [p.fiscal_year for p in cal.year_ends]
        assert labels == sorted(set(labels)), t


# ----------------------------------------------------------------------------- labels
def test_labels_come_from_period_dates_not_the_filing():
    _, cal = load("MSFT")
    # an FY2024 value repeated in the FY2026 10-K is still FY2024
    assert cal.label(date(2023, 7, 1), date(2024, 6, 30)) == (2024, "FY")
    assert cal.label(date(2025, 10, 1), date(2025, 12, 31)) == (2026, "Q2")
    assert cal.label(date(2025, 7, 1), date(2025, 12, 31)) == (2026, None)  # 6-month YTD
    assert cal.label(None, date(2026, 6, 30)) == (2026, "FY")  # balance at year end
    assert cal.label(None, date(2026, 3, 31)) == (2026, "Q3")
    assert cal.label(None, date(2026, 2, 14)) == (2026, None)  # not a period end


def test_standalone_fourth_quarter_is_labelled_q4():
    _, cal = load("MSFT")
    assert cal.label(date(2026, 4, 1), date(2026, 6, 30)) == (2026, "Q4")


def test_dates_after_the_last_10k_and_before_the_first():
    _, cal = load("MSFT")
    assert cal.fiscal_year_of(date(2026, 7, 2)) == 2027
    assert cal.fiscal_year_of(date(2027, 6, 30)) == 2027
    assert cal.fiscal_year_of(date(2028, 1, 15)) == 2028
    assert cal.fiscal_year_of(date(2001, 3, 31)) == 2001  # before XBRL: nominal year end


@pytest.mark.parametrize(
    ("d", "fye", "fy"),
    [
        (date(2010, 9, 25), "0925", 2010),
        (date(2010, 10, 1), "0925", 2010),  # 53-week year ending a week late
        (date(2010, 12, 25), "0925", 2011),
        (date(2011, 1, 2), "0103", 2010),
        (date(2010, 12, 20), "0103", 2010),
        (date(2026, 1, 25), "0131", 2026),
        (date(2024, 2, 29), "0229", 2024),  # a "0229" year end must not crash
    ],
)
def test_fiscal_year_from_nominal_year_end(d, fye, fy):
    assert fiscal_year_from_fye(d, fye) == fy


# ----------------------------------------------------------------------------- dedupe
def test_dedupe_keeps_the_latest_filing_so_restatements_win():
    original = fact(value=100, accession_no="a1", filed_at=date(2025, 7, 30))
    restated = fact(value=95, accession_no="a2", filed_at=date(2026, 7, 30))
    other_period = fact(value=50, start="2024-07-01", end="2025-06-30")
    out = dedupe([restated, original, other_period])
    assert sorted(f.value for f in out) == [50, 95]


def test_instant_facts_dedupe_too():
    a = fact(start=None, value=1, filed_at=date(2025, 1, 1))
    b = fact(start=None, value=2, filed_at=date(2026, 1, 1))
    assert [f.value for f in dedupe([a, b])] == [2]


def test_real_facts_repeat_and_dedupe_to_one_per_period():
    facts, _ = load("MSFT")
    out = dedupe(facts)
    assert len(out) < len(facts) / 1.5  # most values appear in 2-3 filings
    keys = [(f.concept, f.unit, f.period_start, f.period_end) for f in out]
    assert len(keys) == len(set(keys))


# ----------------------------------------------------------------------------- parsing
def test_iter_facts_keeps_annual_and_quarterly_forms_only():
    data = {
        "cik": 789019,
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2025-07-01", "end": "2026-06-30", "val": 10,
                             "accn": "a1", "filed": "2026-07-30", "form": "10-K"},
                            {"start": "2025-07-01", "end": "2026-06-30", "val": 10,
                             "accn": "a2", "filed": "2026-08-01", "form": "8-K"},
                            {"end": "2026-06-30", "val": None, "accn": "a3",
                             "filed": "2026-07-30", "form": "10-K"},
                        ]
                    }
                }
            },
            "ifrs-full": {"Revenue": {"units": {"USD": [{"end": "2026-06-30", "val": 1,
                          "accn": "a4", "filed": "2026-07-30", "form": "10-K"}]}}},
        },
    }  # fmt: skip
    [f] = list(iter_facts(data))
    assert (f.cik, f.concept, f.value, f.days, f.is_instant) == (
        "0000789019", "us-gaap:Revenues", 10, 365, False,
    )  # fmt: skip


def test_bronze_key_has_one_copy_per_day():
    assert bronze_key("789019", date(2026, 12, 25)) == "bronze/xbrl/0000789019/2026-12-25.json"
