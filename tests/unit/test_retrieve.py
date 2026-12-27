"""Which filings a search covers, and the 10-K -> 10-Q item map."""

from datetime import date

from filinglens.copilot.retrieve import pick_filings, search_items


def _f(acc, form, fy, fp, d):
    return {"accession_no": acc, "form": form, "fiscal_year": fy, "fiscal_period": fp,
            "report_date": date.fromisoformat(d)}  # fmt: skip


# newest first, as _FILINGS_SQL returns them (a June fiscal year, like Microsoft's)
FILINGS = [
    _f("q27-1", "10-Q", 2027, "Q1", "2026-09-30"),
    _f("k26", "10-K", 2026, "FY", "2026-06-30"),
    _f("q26-3", "10-Q", 2026, "Q3", "2026-03-31"),
    _f("q26-2", "10-Q", 2026, "Q2", "2025-12-31"),
    _f("q26-1", "10-Q", 2026, "Q1", "2025-09-30"),
    _f("k25", "10-K", 2025, "FY", "2025-06-30"),
]


def test_default_is_the_latest_10k_only():
    assert pick_filings(FILINGS, (), (), ()) == ["k26"]
    assert pick_filings(FILINGS, ("10-K",), (2025,), ()) == ["k25"]
    assert pick_filings(FILINGS, (), (2024,), ()) == []


def test_10q_choices():
    assert pick_filings(FILINGS, ("10-Q",), (), ()) == ["q27-1"]  # latest quarter
    assert pick_filings(FILINGS, ("10-Q",), (), ("Q2",)) == ["q26-2"]  # its latest Q2
    assert pick_filings(FILINGS, ("10-Q",), (2026,), ("Q1", "Q3")) == ["q26-1", "q26-3"]
    assert pick_filings(FILINGS, ("10-Q",), (2026,), ()) == ["q26-3", "q26-2", "q26-1"]
    assert pick_filings(FILINGS, ("10-Q",), (2025,), ("Q1",)) == []


def test_both_forms():
    assert pick_filings(FILINGS, ("10-K", "10-Q"), (), ()) == ["k26", "q27-1"]


def test_items_are_mapped_for_10qs_only():
    assert search_items(("1A", "7"), ()) == ["1A", "7"]
    assert search_items(("1A", "7"), ("10-K",)) == ["1A", "7"]
    assert search_items(("1A", "7", "1"), ("10-Q",)) == ["1A", "7", "1", "II-1A", "I-2"]
    assert search_items((), ("10-Q",)) == []
