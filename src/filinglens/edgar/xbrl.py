"""XBRL company facts from data.sec.gov.

One JSON per company holds every fact the company has reported in XBRL, with each value
repeated in every later filing that shows it as a comparison. This module downloads the JSON
(one copy per day in bronze) and flattens it into fact rows. Deduplication and fiscal-period
labels happen in `filinglens.pipeline.xbrl`.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from filinglens.edgar.client import EdgarClient, Fetched
from filinglens.edgar.submissions import pad_cik

COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
# Taxonomies we load. us-gaap holds the financial statements; dei holds cover-page facts
# (shares outstanding, public float).
TAXONOMIES = ("us-gaap", "dei")
# Facts reported in these forms are loaded. 8-K exhibits and registration statements
# repeat the same values and add nothing for annual and quarterly numbers.
FACT_FORMS = frozenset({"10-K", "10-K/A", "10-KT", "10-KT/A", "10-Q", "10-Q/A"})


@dataclass(frozen=True)
class RawFact:
    cik: str
    concept: str  # "us-gaap:Revenues"
    unit: str  # "USD", "shares", "USD/shares"
    value: float | int
    period_start: date | None  # None for instant (point-in-time) facts
    period_end: date
    accession_no: str
    filed_at: date
    form: str

    @property
    def is_instant(self) -> bool:
        return self.period_start is None

    @property
    def days(self) -> int | None:
        """Length of a duration fact in days, both ends included."""
        if self.period_start is None:
            return None
        return (self.period_end - self.period_start).days + 1


def bronze_key(cik: str, day: date | None = None) -> str:
    day = day or datetime.now(UTC).date()
    return f"bronze/xbrl/{pad_cik(cik)}/{day.isoformat()}.json"


def fetch_companyfacts(client: EdgarClient, cik: str, day: date | None = None) -> Fetched:
    """Download (or reuse today's copy of) a company's facts JSON.

    The bronze key carries the date, so a re-run on the same day reads the stored copy and a
    run on the next day downloads the current version.
    """
    cik = pad_cik(cik)
    return client.fetch(COMPANYFACTS_URL.format(cik=cik), ttl=None, key=bronze_key(cik, day))


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def iter_facts(data: dict[str, Any], cik: str | None = None) -> Iterator[RawFact]:
    """Flatten a companyfacts JSON into one RawFact per reported value (duplicates kept)."""
    cik = pad_cik(cik if cik is not None else data["cik"])
    facts = data.get("facts", {})
    for taxonomy in TAXONOMIES:
        for name, body in facts.get(taxonomy, {}).items():
            concept = f"{taxonomy}:{name}"
            for unit, values in body.get("units", {}).items():
                for v in values:
                    form = v.get("form")
                    if form not in FACT_FORMS or v.get("val") is None:
                        continue
                    start = _d(v.get("start"))
                    end = _d(v["end"])
                    if end is None or (start is not None and start > end):
                        continue
                    yield RawFact(
                        cik=cik,
                        concept=concept,
                        unit=unit,
                        value=v["val"],
                        period_start=start,
                        period_end=end,
                        accession_no=v["accn"],
                        filed_at=date.fromisoformat(v["filed"]),
                        form=form,
                    )
