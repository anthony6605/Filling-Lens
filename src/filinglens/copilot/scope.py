"""Work out which companies and fiscal years a question is about, without an LLM.

Phase 1 uses explicit request parameters first, then simple matching of tickers and company
names, and defaults to each company's latest parsed 10-K. Phase 2 replaces this with the
LLM router.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import psycopg

from filinglens.config import load_yaml

_SUFFIX_RE = re.compile(
    r"[,.]?\s+(inc|corp|corporation|co|company|ltd|plc|holdings|platforms|& co)\.?$", re.I
)
_YEAR_RE = re.compile(r"\b(?:fy|fiscal(?:\s+year)?)\s*'?(\d{2}|\d{4})\b|\b(20\d{2})\b", re.I)


@dataclass(frozen=True)
class Company:
    ticker: str
    name: str
    ciks: tuple[str, ...]


@dataclass(frozen=True)
class Scope:
    companies: tuple[Company, ...]
    fiscal_years: tuple[int, ...]  # empty -> latest per company
    items: tuple[str, ...] = ()  # 10-K item names; mapped to 10-Q items when searching 10-Qs
    forms: tuple[str, ...] = ()  # empty -> 10-K
    quarters: tuple[str, ...] = ()  # Q1-Q3, for 10-Qs


def _clean_name(name: str) -> str:
    prev = None
    name = name.lower().strip()
    while prev != name:
        prev, name = name, _SUFFIX_RE.sub("", name).strip()
    return name


def load_companies(conn: psycopg.Connection) -> dict[str, Company]:
    rows = conn.execute(
        "SELECT ticker, array_agg(cik ORDER BY role) AS ciks,"
        " max(name) FILTER (WHERE role = 'current') AS name"
        " FROM silver.companies GROUP BY ticker"
    ).fetchall()
    return {r["ticker"]: Company(r["ticker"], r["name"], tuple(r["ciks"])) for r in rows}


def _alias_patterns(companies: dict[str, Company]) -> list[tuple[re.Pattern[str], str]]:
    cfg = load_yaml("company_aliases.yaml")
    aliases = cfg.get("aliases", {})
    case_sensitive = {w.lower() for w in cfg.get("case_sensitive", [])}
    pats: list[tuple[re.Pattern[str], str]] = []
    for ticker, c in companies.items():
        # tickers must be upper case in the question ("META", not "meta" the word)
        pats.append((re.compile(rf"(?<![A-Za-z]){re.escape(ticker)}(?![A-Za-z])"), ticker))
        names = {_clean_name(c.name)} | {a.lower() for a in aliases.get(ticker, [])}
        for n in sorted(names, key=len, reverse=True):
            if len(n) < 3:
                continue
            if n in case_sensitive:  # "Meta" the company, not "meta" the word
                word = re.escape(n[0].upper() + n[1:])
                pats.append((re.compile(rf"(?<![A-Za-z]){word}(?![A-Za-z])"), ticker))
            else:
                pats.append((re.compile(rf"(?<![a-z]){re.escape(n)}(?![a-z])", re.I), ticker))
    return pats


def find_companies(question: str, companies: dict[str, Company]) -> list[str]:
    found: dict[str, int] = {}
    for pat, ticker in _alias_patterns(companies):
        m = pat.search(question)
        if m and (ticker not in found or m.start() < found[ticker]):
            found[ticker] = m.start()
    return sorted(found, key=found.get)


def find_years(question: str) -> list[int]:
    years = []
    for m in _YEAR_RE.finditer(question):
        y = m.group(1) or m.group(2)
        year = int(y) + 2000 if len(y) == 2 else int(y)
        if 2000 <= year <= 2100 and year not in years:
            years.append(year)
    return years


def resolve_scope(
    conn: psycopg.Connection,
    question: str,
    *,
    tickers: list[str] | None = None,
    fiscal_years: list[int] | None = None,
) -> Scope:
    companies = load_companies(conn)
    if tickers:
        unknown = [t for t in tickers if t.upper() not in companies]
        if unknown:
            raise KeyError(f"Unknown ticker(s): {unknown}")
        chosen = [t.upper() for t in tickers]
    else:
        chosen = find_companies(question, companies)
    years = list(fiscal_years) if fiscal_years else find_years(question)
    return Scope(tuple(companies[t] for t in chosen), tuple(years))
