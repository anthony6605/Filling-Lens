"""Run the alert rules: find filings, write one ops.alerts row each, send, record the result.

An alert row is inserted (status 'pending') before its email is sent, under the UNIQUE
accession_no, so the same filing never gets two alerts, even if two runs overlap. A failed
send is marked 'failed' and retried on later runs until max_attempts.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import psycopg

from filinglens.alerts.emails import Email, render
from filinglens.alerts.rules import AlertConfig, Candidate, find_candidates, latest_8k
from filinglens.alerts.sender import Sender
from filinglens.pipeline.ingest import StepResult

log = logging.getLogger(__name__)

_INSERT = """
INSERT INTO ops.alerts (accession_no, cik, ticker, kind, form, items, filed_at, subject, body,
                        recipients, channel)
VALUES (%(accession_no)s, %(cik)s, %(ticker)s, %(kind)s, %(form)s, %(items)s, %(filed_at)s,
        %(subject)s, %(body)s, %(recipients)s, %(channel)s)
ON CONFLICT (accession_no) DO NOTHING
RETURNING alert_id
"""

_RETRY = """
SELECT alert_id, subject, body FROM ops.alerts
WHERE status IN ('pending', 'failed') AND attempts < %s
ORDER BY alert_id
FOR UPDATE SKIP LOCKED
"""


def _deliver(conn: psycopg.Connection, sender: Sender, alert_id: int, email: Email) -> bool:
    try:
        sender.send(email)
    except Exception as e:  # any send failure is recorded and retried later
        error = f"{type(e).__name__}: {e}"[:500]
        log.warning("alert %s failed: %s", alert_id, error)
        conn.execute(
            "UPDATE ops.alerts SET status = 'failed', attempts = attempts + 1, error = %s"
            " WHERE alert_id = %s",
            (error, alert_id),
        )
        return False
    conn.execute(
        "UPDATE ops.alerts SET status = 'sent', attempts = attempts + 1, error = NULL,"
        " sent_at = now() WHERE alert_id = %s",
        (alert_id,),
    )
    return True


def _params(cand: Candidate, email: Email, sender: Sender) -> dict:
    return {
        "accession_no": cand.accession_no,
        "cik": cand.cik,
        "ticker": cand.ticker,
        "kind": cand.kind,
        "form": cand.form,
        "items": list(cand.matched_items) or None,
        "filed_at": cand.filed_at,
        "subject": email.subject,
        "body": email.body,
        "recipients": sender.recipients,
        "channel": sender.channel,
    }


def run_alerts(
    conn: psycopg.Connection,
    sender: Sender,
    cfg: AlertConfig | None = None,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> StepResult:
    """Send every alert that is due. With dry_run, only list them (nothing written or sent)."""
    cfg = cfg or AlertConfig.load()
    now = now or datetime.now(UTC)
    result = StepResult()
    retried = 0
    if not dry_run:
        with conn.transaction():
            for row in conn.execute(_RETRY, (cfg.max_attempts,)).fetchall():
                retried += 1
                email = Email(subject=row["subject"], body=row["body"])
                if _deliver(conn, sender, row["alert_id"], email):
                    result.rows_out += 1
                else:
                    result.rows_rejected += 1

    ready, waiting = find_candidates(conn, cfg, now=now)
    result.rows_in = len(ready) + len(waiting)
    planned = []
    for cand in ready:
        email = render(cand, cfg)
        planned.append({"accession_no": cand.accession_no, "subject": email.subject})
        if dry_run:
            continue
        row = conn.execute(_INSERT, _params(cand, email, sender)).fetchone()
        if not row:  # another run claimed it first
            continue
        if _deliver(conn, sender, row["alert_id"], email):
            result.rows_out += 1
        else:
            result.rows_rejected += 1
    result.detail = {
        "channel": sender.channel,
        "dry_run": dry_run,
        "alerts": planned,
        "retried": retried,
        "waiting_for_report": [c.accession_no for c in waiting],
    }
    log.info(
        "alerts: %d due, %d sent, %d failed, %d waiting for a report, %d retried",
        len(ready),
        result.rows_out,
        result.rows_rejected,
        len(waiting),
        retried,
    )
    return result


def send_test_alert(
    conn: psycopg.Connection,
    sender: Sender,
    cfg: AlertConfig | None = None,
    *,
    ticker: str | None = None,
    accession_no: str | None = None,
) -> Email:
    """Render the newest real 8-K with a watched item and send it marked [TEST].
    Not stored in ops.alerts, so it never blocks the real alert for that filing."""
    cfg = cfg or AlertConfig.load()
    cand = latest_8k(conn, cfg, ticker=ticker, accession_no=accession_no)
    if cand is None:
        raise LookupError("no 8-K with a watched item found (run `filinglens ingest list` first)")
    email = render(cand, cfg)
    email = Email(subject="[TEST] " + email.subject, body=email.body)
    sender.send(email)
    return email
