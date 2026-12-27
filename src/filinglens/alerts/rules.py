"""Which filings trigger an alert (config/alerts.yaml).

- an 8-K (or 8-K/A) from a watchlist company that lists at least one watched item;
- a new periodic report (10-K, 10-Q) from a watchlist company.

Only filings filed in the last `max_age_days` days qualify, and never one that already has a
row in ops.alerts. A 10-K waits up to `report_wait_hours` for its what-changed report.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import psycopg

from filinglens.config import load_yaml

EIGHT_K_FORMS = ("8-K", "8-K/A")


@dataclass(frozen=True)
class AlertConfig:
    watchlist: tuple[str, ...]
    eight_k_items: dict[str, str]
    periodic_forms: tuple[str, ...]
    max_age_days: int = 3
    report_wait_hours: float = 24
    max_attempts: int = 3
    wait_forms: tuple[str, ...] = ("10-K",)  # forms that get a what-changed report

    @classmethod
    def load(cls) -> AlertConfig:
        raw = load_yaml("alerts.yaml")
        pipeline = load_yaml("pipeline.yaml")
        # What-changed reports exist for the forms whose risk factors are extracted (10-K).
        return cls.from_dict(raw, wait_forms=pipeline.get("extract_risk_forms", ["10-K"]))

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, wait_forms=("10-K",)) -> AlertConfig:
        items = {str(k): str(v) for k, v in (raw.get("eight_k_items") or {}).items()}
        cfg = cls(
            watchlist=tuple(str(t).upper().strip() for t in raw.get("watchlist") or ()),
            eight_k_items=items,
            periodic_forms=tuple(raw.get("periodic_forms") or ()),
            max_age_days=int(raw.get("max_age_days", 3)),
            report_wait_hours=float(raw.get("report_wait_hours", 24)),
            max_attempts=int(raw.get("max_attempts", 3)),
            wait_forms=tuple(wait_forms),
        )
        if not cfg.watchlist:
            raise ValueError("config/alerts.yaml: watchlist is empty")
        if cfg.max_age_days < 0 or cfg.max_attempts < 1:
            raise ValueError("config/alerts.yaml: max_age_days >= 0 and max_attempts >= 1")
        return cfg

    def item_label(self, item: str) -> str:
        return self.eight_k_items.get(item, "")


@dataclass
class Candidate:
    accession_no: str
    cik: str
    ticker: str
    company: str
    form: str
    filed_at: date
    listed_at: datetime
    primary_doc: str | None
    items: tuple[str, ...]  # every item on the filing
    kind: str  # '8-K' or 'periodic'
    matched_items: tuple[str, ...] = ()
    changes: dict[str, Any] | None = None  # gold.mart_filing_changes row, if any
    note: str | None = field(default=None)  # why the email has no report

    @property
    def document_url(self) -> str:
        base = self.index_url
        return base + self.primary_doc if self.primary_doc else base

    @property
    def index_url(self) -> str:
        return (
            f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/"
            f"{self.accession_no.replace('-', '')}/"
        )


_CANDIDATES_SQL = """
SELECT m.accession_no, m.cik, c.ticker, cur.name AS company, m.form, m.filed_at, m.listed_at,
       m.primary_doc, coalesce(m.items, '{}') AS items
FROM bronze.filing_manifest m
JOIN silver.companies c ON c.cik = m.cik
JOIN silver.companies cur ON cur.ticker = c.ticker AND cur.role = 'current'
WHERE c.ticker = ANY(%(watchlist)s)
  AND m.filed_at >= %(since)s
  AND (
        (m.form = ANY(%(eight_k_forms)s) AND coalesce(m.items, '{}') && %(items)s)
     OR m.form = ANY(%(periodic_forms)s)
  )
  AND NOT EXISTS (SELECT 1 FROM ops.alerts a WHERE a.accession_no = m.accession_no)
ORDER BY m.filed_at, m.accession_no
"""

_CHANGES_SQL = """
SELECT * FROM gold.mart_filing_changes WHERE accession_no = %s
"""


def _to_candidate(row: dict[str, Any], cfg: AlertConfig) -> Candidate:
    items = tuple(row["items"] or ())
    is_8k = row["form"] in EIGHT_K_FORMS
    return Candidate(
        accession_no=row["accession_no"],
        cik=row["cik"],
        ticker=row["ticker"],
        company=row["company"],
        form=row["form"],
        filed_at=row["filed_at"],
        listed_at=row["listed_at"],
        primary_doc=row["primary_doc"],
        items=items,
        kind="8-K" if is_8k else "periodic",
        matched_items=tuple(i for i in items if i in cfg.eight_k_items) if is_8k else (),
    )


def filing_changes(conn: psycopg.Connection, accession_no: str) -> dict[str, Any] | None:
    """The published what-changed row for a filing, or None (no table yet, or no row)."""
    try:
        with conn.transaction():
            row = conn.execute(_CHANGES_SQL, (accession_no,)).fetchone()
    except psycopg.errors.UndefinedTable:
        return None
    return dict(row) if row else None


def find_candidates(
    conn: psycopg.Connection, cfg: AlertConfig, *, now: datetime
) -> tuple[list[Candidate], list[Candidate]]:
    """Filings ready to alert on now, and 10-Ks still waiting for their what-changed report."""
    since = now.date() - timedelta(days=cfg.max_age_days)
    rows = conn.execute(
        _CANDIDATES_SQL,
        {
            "watchlist": list(cfg.watchlist),
            "since": since,
            "eight_k_forms": list(EIGHT_K_FORMS),
            "items": list(cfg.eight_k_items),
            "periodic_forms": list(cfg.periodic_forms),
        },
    ).fetchall()
    ready: list[Candidate] = []
    waiting: list[Candidate] = []
    wait = timedelta(hours=cfg.report_wait_hours)
    for row in rows:
        cand = _to_candidate(row, cfg)
        if cand.kind == "periodic":
            cand.changes = filing_changes(conn, cand.accession_no)
            has_report = bool(cand.changes and cand.changes.get("has_report"))
            if not has_report:
                if cand.form in cfg.wait_forms and now < cand.listed_at + wait:
                    waiting.append(cand)
                    continue
                cand.note = (
                    "The what-changed report for this filing is not ready yet."
                    if cand.form in cfg.wait_forms
                    else f"What-changed reports are not produced for {cand.form} filings yet."
                )
        ready.append(cand)
    return ready, waiting


_LATEST_8K_SQL = """
SELECT m.accession_no, m.cik, c.ticker, cur.name AS company, m.form, m.filed_at, m.listed_at,
       m.primary_doc, coalesce(m.items, '{}') AS items
FROM bronze.filing_manifest m
JOIN silver.companies c ON c.cik = m.cik
JOIN silver.companies cur ON cur.ticker = c.ticker AND cur.role = 'current'
WHERE c.ticker = ANY(%(tickers)s) AND m.form = ANY(%(forms)s)
  AND coalesce(m.items, '{}') && %(items)s
  AND (%(accession)s::text IS NULL OR m.accession_no = %(accession)s)
ORDER BY m.filed_at DESC, m.accession_no DESC
LIMIT 1
"""


def latest_8k(
    conn: psycopg.Connection,
    cfg: AlertConfig,
    *,
    ticker: str | None = None,
    accession_no: str | None = None,
) -> Candidate | None:
    """The newest real 8-K with a watched item (for a test alert), ignoring age and history."""
    tickers = [ticker.upper()] if ticker else list(cfg.watchlist)
    row = conn.execute(
        _LATEST_8K_SQL,
        {
            "tickers": tickers,
            "forms": list(EIGHT_K_FORMS),
            "items": list(cfg.eight_k_items),
            "accession": accession_no,
        },
    ).fetchone()
    return _to_candidate(row, cfg) if row else None
