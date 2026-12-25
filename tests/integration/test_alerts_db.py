"""Alerts end to end on a throwaway database: which filings trigger, no repeats, the 10-K
wait for its report, and retries after a failed send."""

from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row

from filinglens.alerts.rules import AlertConfig
from filinglens.alerts.run import run_alerts, send_test_alert
from filinglens.db.migrate import migrate

pytestmark = pytest.mark.integration

NVDA, OLD_NVDA, JPM = "0001045810", "0000000042", "0000019617"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CFG = AlertConfig.from_dict(
    {
        "watchlist": ["NVDA", "AAPL"],
        "eight_k_items": {"1.01": "Material agreement", "2.02": "Results", "5.02": "Officers"},
        "periodic_forms": ["10-K", "10-Q"],
        "max_age_days": 3,
        "report_wait_hours": 24,
        "max_attempts": 3,
    }
)


class Recorder:
    channel = "log"

    def __init__(self, fail: bool = False):
        self.recipients = ["test@example.com"]
        self.sent = []
        self.fail = fail

    def send(self, email):
        if self.fail:
            raise ConnectionRefusedError("smtp down")
        self.sent.append(email)


def add(conn, acc, cik, form, filed, items=None, listed_at=None):
    conn.execute(
        "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, primary_doc,"
        " items, listed_at) VALUES (%s, %s, %s, %s, 'doc.htm', %s, %s)",
        (acc, cik, form, filed, items, listed_at or NOW - timedelta(days=1)),
    )


@pytest.fixture
def conn(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as c:
        c.execute("TRUNCATE bronze.filing_manifest, silver.companies CASCADE")
        c.execute(
            "INSERT INTO silver.companies (cik, ticker, name, role, successor_cik) VALUES"
            " (%s, 'NVDA', 'NVIDIA CORP', 'current', NULL),"
            " (%s, 'NVDA', 'OLD NVIDIA NAME', 'predecessor', %s),"
            " (%s, 'JPM', 'JPMORGAN CHASE & CO', 'current', NULL)",
            (NVDA, OLD_NVDA, NVDA, JPM),
        )
        d = date(2026, 12, 9)
        add(c, "a-8k-officer", NVDA, "8-K", d, ["5.02", "9.01"])  # alert
        add(c, "b-8k-other", NVDA, "8-K", d, ["8.01"])  # item not watched
        add(c, "c-8k-jpm", JPM, "8-K", d, ["2.02"])  # not on the watchlist
        add(c, "d-8k-old", NVDA, "8-K", date(2026, 11, 1), ["2.02"])  # too old
        add(c, "e-10q", NVDA, "10-Q", date(2026, 12, 8))  # alert, no report for 10-Qs
        add(c, "f-10k", NVDA, "10-K", d, listed_at=NOW - timedelta(hours=1))  # waits
        add(c, "g-8ka-pred", OLD_NVDA, "8-K/A", date(2026, 12, 10), ["1.01"])  # alert
        yield c


def alerts(conn):
    return {
        r["accession_no"]: r
        for r in conn.execute("SELECT * FROM ops.alerts ORDER BY alert_id").fetchall()
    }


def test_rules_dedupe_and_report_wait(conn):
    rec = Recorder()
    first = run_alerts(conn, rec, CFG, now=NOW)
    assert (first.rows_out, first.rows_rejected) == (3, 0)
    assert first.detail["waiting_for_report"] == ["f-10k"]
    rows = alerts(conn)
    assert set(rows) == {"a-8k-officer", "e-10q", "g-8ka-pred"}
    assert all(r["status"] == "sent" and r["attempts"] == 1 for r in rows.values())
    assert rows["a-8k-officer"]["items"] == ["5.02"]
    # a predecessor CIK's filing is attributed to the current company
    g = rows["g-8ka-pred"]
    assert g["ticker"] == "NVDA" and g["subject"] == (
        "[FilingLens] NVDA 8-K/A (amendment): 1.01 Material agreement"
    )
    assert "NVIDIA CORP (NVDA) filed an 8-K/A" in g["body"]
    assert "not produced for 10-Q filings yet" in rows["e-10q"]["body"]
    assert rows["e-10q"]["recipients"] == ["test@example.com"]

    # running again sends nothing: never two alerts for the same filing
    again = run_alerts(conn, rec, CFG, now=NOW + timedelta(minutes=30))
    assert again.rows_out == 0 and len(rec.sent) == 3

    # after report_wait_hours the 10-K goes out without its report
    later = run_alerts(conn, rec, CFG, now=NOW + timedelta(hours=25))
    assert later.rows_out == 1
    assert rec.sent[-1].subject == "[FilingLens] NVDA filed its 10-K"
    assert "report for this filing is not ready yet" in rec.sent[-1].body


def test_dry_run_writes_and_sends_nothing(conn):
    rec = Recorder()
    result = run_alerts(conn, rec, CFG, now=NOW, dry_run=True)
    assert len(result.detail["alerts"]) == 3 and rec.sent == []
    assert alerts(conn) == {}


def test_failed_send_is_retried_until_max_attempts(conn):
    down = Recorder(fail=True)
    failed = run_alerts(conn, down, CFG, now=NOW)
    assert (failed.rows_out, failed.rows_rejected) == (0, 3)
    rows = alerts(conn)
    assert all(r["status"] == "failed" and r["attempts"] == 1 for r in rows.values())
    assert rows["a-8k-officer"]["error"] == "ConnectionRefusedError: smtp down"

    run_alerts(conn, down, CFG, now=NOW)  # attempt 2 fails too
    up = Recorder()
    retried = run_alerts(conn, up, CFG, now=NOW)  # attempt 3 succeeds
    assert retried.detail["retried"] == 3 and retried.rows_out == 3
    rows = alerts(conn)
    assert all(r["status"] == "sent" and r["attempts"] == 3 for r in rows.values())
    assert all(r["error"] is None and r["sent_at"] for r in rows.values())

    # a new alert that fails max_attempts times is left alone afterwards
    add(conn, "h-8k-results", NVDA, "8-K", date(2026, 12, 10), ["2.02"])
    for _ in range(3):
        run_alerts(conn, down, CFG, now=NOW)
    assert alerts(conn)["h-8k-results"]["attempts"] == 3
    final = run_alerts(conn, up, CFG, now=NOW)
    assert final.detail["retried"] == 0 and alerts(conn)["h-8k-results"]["status"] == "failed"


def test_test_alert_uses_newest_real_8k_and_is_not_stored(conn):
    run_alerts(conn, Recorder(), CFG, now=NOW)  # g already alerted
    rec = Recorder()
    email = send_test_alert(conn, rec, CFG)
    assert email.subject.startswith("[TEST] [FilingLens] NVDA 8-K/A")
    assert rec.sent == [email]
    old = send_test_alert(conn, rec, CFG, accession_no="d-8k-old")  # age is ignored
    assert "2.02 Results" in old.subject
    assert len(alerts(conn)) == 3
    with pytest.raises(LookupError):
        send_test_alert(conn, rec, CFG, ticker="AAPL")
