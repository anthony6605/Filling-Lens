"""Ticker -> CIK resolution and parsing of the submissions API.

Endpoints (see the build plan, section 5):
- https://www.sec.gov/files/company_tickers.json
- https://data.sec.gov/submissions/CIK##########.json (+ older pages listed under filings.files)
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from filinglens.edgar.client import SUBMISSIONS_TTL, TICKERS_TTL, EdgarClient

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"
FILING_INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/"


def pad_cik(cik: int | str) -> str:
    return str(int(cik)).zfill(10)


@dataclass(frozen=True)
class Filing:
    accession_no: str
    cik: str
    form: str
    filed_at: date
    report_date: date | None
    primary_doc: str | None
    items: tuple[str, ...] = ()

    @property
    def is_amendment(self) -> bool:
        return self.form.endswith("/A")

    @property
    def document_url(self) -> str:
        return ARCHIVE_URL.format(
            cik_int=int(self.cik),
            acc_nodash=self.accession_no.replace("-", ""),
            doc=self.primary_doc,
        )

    @property
    def index_url(self) -> str:
        return FILING_INDEX_URL.format(
            cik_int=int(self.cik), acc_nodash=self.accession_no.replace("-", "")
        )


@dataclass(frozen=True)
class CompanyInfo:
    cik: str
    ticker: str
    name: str
    sic: str | None
    fiscal_year_end: str | None  # "MMDD", e.g. "0927"
    former_names: tuple[str, ...] = field(default_factory=tuple)


def resolve_ciks(client: EdgarClient, tickers: Iterable[str]) -> dict[str, str]:
    """Map tickers to 10-digit CIKs. Raises if a ticker is unknown."""
    data = client.fetch(TICKERS_URL, ttl=TICKERS_TTL).json()
    by_ticker = {row["ticker"].upper(): pad_cik(row["cik_str"]) for row in data.values()}
    out, missing = {}, []
    for t in tickers:
        key = t.upper().replace(".", "-")  # BRK.B is listed as BRK-B
        if key in by_ticker:
            out[t.upper()] = by_ticker[key]
        else:
            missing.append(t)
    if missing:
        raise KeyError(f"Tickers not found in company_tickers.json: {missing}")
    return out


def _parse_date(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def _rows(block: dict[str, Any], cik: str) -> Iterator[Filing]:
    n = len(block.get("accessionNumber", []))
    for i in range(n):
        items_raw = (block.get("items") or [""] * n)[i] or ""
        yield Filing(
            accession_no=block["accessionNumber"][i],
            cik=cik,
            form=block["form"][i],
            filed_at=date.fromisoformat(block["filingDate"][i]),
            report_date=_parse_date((block.get("reportDate") or [None] * n)[i]),
            primary_doc=(block.get("primaryDocument") or [None] * n)[i] or None,
            items=tuple(x.strip() for x in items_raw.split(",") if x.strip()),
        )


class Submissions:
    """One company's submissions JSON, with lazy access to older pages."""

    def __init__(self, client: EdgarClient, cik: str, ticker: str):
        self.client = client
        self.cik = pad_cik(cik)
        self.ticker = ticker
        self.raw = client.fetch(SUBMISSIONS_URL.format(cik=self.cik), ttl=SUBMISSIONS_TTL).json()

    @property
    def company(self) -> CompanyInfo:
        r = self.raw
        return CompanyInfo(
            cik=self.cik,
            ticker=self.ticker,
            name=r.get("name", ""),
            sic=r.get("sic") or None,
            fiscal_year_end=r.get("fiscalYearEnd") or None,
            former_names=tuple(f.get("name", "") for f in r.get("formerNames", [])),
        )

    def recent(self) -> Iterator[Filing]:
        yield from _rows(self.raw["filings"]["recent"], self.cik)

    def all(self) -> Iterator[Filing]:
        """Recent filings, then older pages (each fetched only when reached)."""
        yield from self.recent()
        for page in self.raw["filings"].get("files", []):
            url = SUBMISSIONS_PAGE_URL.format(name=page["name"])
            yield from _rows(self.client.fetch(url, ttl=None).json(), self.cik)

    def filings(self, forms: set[str], *, limit: int | None = None) -> list[Filing]:
        """Newest first. Reads older pages only until `limit` filings are found."""
        found: list[Filing] = []
        source = self.all() if limit else self.recent()
        for f in source:
            if f.form in forms:
                found.append(f)
                if limit and len(found) >= limit:
                    break
        return sorted(found, key=lambda f: f.filed_at, reverse=True)


def fiscal_year_for(report_date: date, fiscal_year_end: str | None = None) -> int:
    """Fiscal year of an annual period, named for the calendar year it ends in.

    Apple's year ending 2025-09-27 is FY2025; NVIDIA's ending 2026-01-25 is FY2026. A
    52/53-week year that is meant to end around December 31 can end in the first days of
    January (J&J reports fiscalYearEnd "0103"; a year ending 2027-01-03 is FY2026), so a period
    ending January 1-7 belongs to the previous year. `fiscal_year_end` is kept for phase 2,
    which replaces this with ref.fiscal_calendar.
    """
    if report_date.month == 1 and report_date.day <= 7:
        return report_date.year - 1
    return report_date.year


def fiscal_quarter_for(report_date: date, fiscal_year_end: str) -> tuple[int, str]:
    """(fiscal year, "Q1".."Q4") of a quarter ending on report_date, from the company's
    fiscal year end (MMDD). Used when ref.fiscal_calendar has no matching period yet.

    Apple's quarter ending 2025-12-27 (year ends late September) is FY2026 Q1; Walmart's
    ending 2025-04-30 (year ends January 31) is FY2026 Q1.
    """
    month, day = int(fiscal_year_end[:2]), int(fiscal_year_end[2:])
    end = date(report_date.year, month, min(day, monthrange(report_date.year, month)[1]))
    if end < report_date - timedelta(days=10):  # 52/53-week years end a few days off
        year = report_date.year + 1
        end = date(year, month, min(day, monthrange(year, month)[1]))
    months_left = (end.year - report_date.year) * 12 + end.month - report_date.month
    quarter = min(4, max(1, 4 - round(months_left / 3)))
    return fiscal_year_for(end), f"Q{quarter}"
