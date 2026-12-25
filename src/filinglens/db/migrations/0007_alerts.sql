-- Phase 4: email alerts.
--
-- One row per filing that triggered an alert (an 8-K with a watched item, or a new 10-K/10-Q
-- for a watchlist company). accession_no is UNIQUE: an alert is never repeated for the same
-- filing. A row is written as 'pending' before the email goes out and set to 'sent' after,
-- so a failed send is retried on the next run (up to max_attempts in config/alerts.yaml).
-- Test alerts (`filinglens alerts test`) are not stored.

CREATE TABLE ops.alerts (
    alert_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accession_no  text     NOT NULL UNIQUE REFERENCES bronze.filing_manifest (accession_no),
    cik           char(10) NOT NULL,
    ticker        text     NOT NULL,
    kind          text     NOT NULL CHECK (kind IN ('8-K', 'periodic')),
    form          text     NOT NULL,
    items         text[],                          -- 8-K items that matched the rule
    filed_at      date     NOT NULL,
    subject       text     NOT NULL,
    body          text     NOT NULL,
    recipients    text[]   NOT NULL,
    channel       text     NOT NULL CHECK (channel IN ('smtp', 'log')),
    status        text     NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'sent', 'failed')),
    attempts      integer  NOT NULL DEFAULT 0,
    error         text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    sent_at       timestamptz
);
CREATE INDEX alerts_ticker_idx ON ops.alerts (ticker, filed_at DESC);
CREATE INDEX alerts_status_idx ON ops.alerts (status) WHERE status <> 'sent';
