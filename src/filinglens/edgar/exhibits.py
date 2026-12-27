"""A filing's annual report exhibit (EX-13), from the filing's index page.

https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/<accession>-index.htm
lists every document of a filing in a table (class "tableFile"): Seq | Description |
Document | Type | Size. Like every /Archives/ file, the page is cached for good.
"""

from __future__ import annotations

import re

from selectolax.lexbor import LexborHTMLParser

from filinglens.edgar.client import EdgarClient
from filinglens.edgar.submissions import Filing

_ANNUAL_REPORT_TYPE_RE = re.compile(r"^EX-13(?:\.\d+)?$", re.I)


def index_page_url(filing: Filing) -> str:
    return f"{filing.index_url}{filing.accession_no}-index.htm"


def annual_report_docs(index_html: bytes | str) -> list[str]:
    """File names of the EX-13 documents listed on a filing index page, in listed order."""
    html = index_html.decode("utf-8", "replace") if isinstance(index_html, bytes) else index_html
    tree = LexborHTMLParser(html)
    out: list[str] = []
    for row in tree.css('table.tableFile[summary="Document Format Files"] tr'):
        cells = row.css("td")
        if len(cells) < 4 or not _ANNUAL_REPORT_TYPE_RE.match(cells[3].text(strip=True)):
            continue
        link = cells[2].css_first("a")
        href = (link.attributes.get("href") or "") if link is not None else ""
        name = href.rsplit("/", 1)[-1] if href else cells[2].text(strip=True).split()[0]
        if name and name not in out:
            out.append(name)
    return out


def fetch_annual_report_docs(client: EdgarClient, filing: Filing) -> list[str]:
    return annual_report_docs(client.fetch(index_page_url(filing)).data)
