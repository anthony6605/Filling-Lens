import json
from datetime import date

import pytest

from filinglens.edgar.submissions import (
    Submissions,
    fiscal_quarter_for,
    fiscal_year_for,
    pad_cik,
    resolve_ciks,
)


class FakeFetched:
    def __init__(self, obj):
        self.obj = obj

    def json(self):
        return self.obj


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.urls = []

    def fetch(self, url, ttl=None, key=None):
        self.urls.append(url)
        return FakeFetched(json.loads(json.dumps(self.responses[url])))


def block(rows):
    keys = ["accessionNumber", "filingDate", "reportDate", "form", "primaryDocument", "items"]
    return {k: [r[i] for r in rows] for i, k in enumerate(keys)}


SUB_URL = "https://data.sec.gov/submissions/CIK0000019617.json"
PAGE_URL = "https://data.sec.gov/submissions/CIK0000019617-submissions-001.json"
RESPONSES = {
    "https://www.sec.gov/files/company_tickers.json": {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire"},
    },
    SUB_URL: {
        "name": "JPMORGAN CHASE & CO",
        "fiscalYearEnd": "1231",
        "sic": "6021",
        "formerNames": [{"name": "CHASE MANHATTAN CORP"}],
        "filings": {
            "recent": block(
                [
                    ["a-3", "2026-02-13", "2025-12-31", "10-K", "jpm-2025.htm", ""],
                    ["a-2", "2026-01-14", "2026-01-14", "8-K", "x.htm", "2.02,9.01"],
                ]
            ),
            "files": [{"name": "CIK0000019617-submissions-001.json"}],
        },
    },
    PAGE_URL: block([["a-1", "2025-02-14", "2024-12-31", "10-K", "jpm-2024.htm", ""]]),
}


def test_pad_cik():
    assert pad_cik(320193) == "0000320193"


def test_resolve_ciks_handles_class_share_dots():
    c = FakeClient(RESPONSES)
    assert resolve_ciks(c, ["aapl", "BRK.B"]) == {"AAPL": "0000320193", "BRK.B": "0001067983"}


def test_resolve_ciks_unknown_ticker():
    with pytest.raises(KeyError, match="ZZZZ"):
        resolve_ciks(FakeClient(RESPONSES), ["ZZZZ"])


def test_company_info_and_items():
    s = Submissions(FakeClient(RESPONSES), "19617", "JPM")
    assert s.company.fiscal_year_end == "1231"
    assert s.company.former_names == ("CHASE MANHATTAN CORP",)
    eight_k = next(f for f in s.recent() if f.form == "8-K")
    assert eight_k.items == ("2.02", "9.01")


def test_older_pages_fetched_only_when_needed():
    c = FakeClient(RESPONSES)
    s = Submissions(c, "19617", "JPM")
    assert [f.accession_no for f in s.filings({"10-K"}, limit=1)] == ["a-3"]
    assert PAGE_URL not in c.urls
    assert [f.accession_no for f in s.filings({"10-K"}, limit=2)] == ["a-3", "a-1"]
    assert PAGE_URL in c.urls


def test_document_url():
    s = Submissions(FakeClient(RESPONSES), "19617", "JPM")
    f = next(s.recent())
    assert f.document_url == "https://www.sec.gov/Archives/edgar/data/19617/a3/jpm-2025.htm"


@pytest.mark.parametrize(
    ("report", "fye", "expected"),
    [
        (date(2025, 9, 27), "0927", 2025),  # Apple: late September
        (date(2026, 6, 30), "0630", 2026),  # Microsoft: June
        (date(2026, 1, 25), "0131", 2026),  # NVIDIA: late January is named for that year
        (date(2026, 1, 31), "0131", 2026),  # Walmart
        (date(2025, 12, 28), "0103", 2025),  # J&J 52/53-week year ending in December
        (date(2027, 1, 3), "0103", 2026),  # ... or spilling into early January
        (date(2022, 1, 1), "1231", 2021),
        (date(2025, 12, 31), "1231", 2025),
    ],
)
def test_fiscal_year_for(report, fye, expected):
    assert fiscal_year_for(report, fye) == expected


@pytest.mark.parametrize(
    ("report_date", "fye", "expected"),
    [
        ("2025-12-27", "0926", (2026, "Q1")),  # Apple: fiscal year ends late September
        ("2026-06-27", "0926", (2026, "Q3")),
        ("2026-09-30", "0630", (2027, "Q1")),  # Microsoft: June
        ("2026-03-31", "0630", (2026, "Q3")),
        ("2026-04-26", "0125", (2027, "Q1")),  # NVIDIA: late January
        ("2026-10-25", "0125", (2027, "Q3")),
        ("2026-06-30", "1231", (2026, "Q2")),  # calendar year
        ("2026-09-27", "1228", (2026, "Q3")),  # J&J: 52/53-week year near Dec 31
    ],
)
def test_fiscal_quarter_for(report_date, fye, expected):
    assert fiscal_quarter_for(date.fromisoformat(report_date), fye) == expected
