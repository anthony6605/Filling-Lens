-- Phase 3: Write-Audit-Publish for parsed filings, risk-factor extraction, change detector.
--
-- Write:   a downloaded 10-K is parsed into audit.filing_sections / audit.chunks (status
--          'staged'), then its risk factors are extracted into audit.risk_factors.
-- Audit:   code checks the staged rows (filinglens.pipeline.wap).
-- Publish: only a filing that passes every check is copied into the silver tables the
--          copilot reads, in one transaction. A blocked filing changes nothing users see.
--
-- Audit tables take their ids from the silver tables' sequences, so a row keeps its id when
-- it is published, and risk factors can cite chunk ids before the chunks are published.
-- They have no CHECK constraints on purpose: bad rows must be able to land here so the audit
-- can catch and report them. The silver tables keep their constraints as a last line.

ALTER TABLE bronze.filing_manifest DROP CONSTRAINT filing_manifest_status_check;
ALTER TABLE bronze.filing_manifest ADD CONSTRAINT filing_manifest_status_check
    CHECK (status IN ('listed', 'downloaded', 'staged', 'parsed', 'failed'));

-- ---------------------------------------------------------------- audit (write)
CREATE TABLE audit.filing_sections (
    section_id     bigint PRIMARY KEY DEFAULT nextval('silver.filing_sections_section_id_seq'),
    accession_no   text     NOT NULL,
    cik            char(10) NOT NULL,
    form           text     NOT NULL,
    fiscal_year    integer,
    fiscal_period  text,
    item           text     NOT NULL,
    title          text,
    text           text     NOT NULL,
    char_count     integer  NOT NULL,
    text_hash      char(64) NOT NULL,
    method         text     NOT NULL DEFAULT 'heading',
    char_start     integer,
    anchor         text,
    staged_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (accession_no, item)
);

CREATE TABLE audit.chunks (
    chunk_id       bigint PRIMARY KEY DEFAULT nextval('silver.chunks_chunk_id_seq'),
    section_id     bigint   NOT NULL REFERENCES audit.filing_sections (section_id) ON DELETE CASCADE,
    ordinal        integer  NOT NULL,
    text           text     NOT NULL,
    token_count    integer  NOT NULL,
    char_start     integer  NOT NULL,
    char_end       integer  NOT NULL,
    embedding      vector(384),
    accession_no   text     NOT NULL,
    cik            char(10) NOT NULL,
    fiscal_year    integer,
    fiscal_period  text,
    form           text     NOT NULL,
    item           text     NOT NULL,
    UNIQUE (section_id, ordinal)
);
CREATE INDEX audit_chunks_accession_idx ON audit.chunks (accession_no, item);

-- One row per extraction attempt of a staged filing (also when it found nothing or failed).
CREATE TABLE audit.risk_extractions (
    accession_no   text PRIMARY KEY,
    status         text NOT NULL,             -- ok | failed
    error          text,
    n_risks        integer NOT NULL DEFAULT 0,
    n_calls        integer NOT NULL DEFAULT 0,
    cost_usd       numeric(12, 6) NOT NULL DEFAULT 0,
    prompt_version text,
    model          text,
    extracted_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit.risk_factors (
    risk_id        bigint PRIMARY KEY DEFAULT nextval('silver.risk_factors_risk_id_seq'),
    accession_no   text     NOT NULL,
    cik            char(10) NOT NULL,
    fiscal_year    integer,
    ordinal        integer  NOT NULL,         -- order in the filing's Item 1A
    title          text,
    category       text,
    summary        text,
    chunk_ids      bigint[],
    prompt_version text,
    model          text
);
CREATE INDEX audit_risk_factors_accession_idx ON audit.risk_factors (accession_no);

ALTER TABLE silver.risk_factors ADD COLUMN ordinal integer;
CREATE INDEX risk_factors_accession_idx ON silver.risk_factors (accession_no);

-- ---------------------------------------------------------------- change detector (silver)
-- One row per compared pair: a published 10-K and the company's previous published 10-K.
-- Deleting either filing's published rows (a re-publish) deletes the comparison, so it is
-- recomputed from the new rows.
CREATE TABLE silver.filing_changes (
    accession_no        text PRIMARY KEY,
    prior_accession_no  text     NOT NULL,
    cik                 char(10) NOT NULL,
    ticker              text     NOT NULL,
    fiscal_year         integer  NOT NULL,
    prior_fiscal_year   integer  NOT NULL,
    section_stats       jsonb    NOT NULL,   -- {item: {same, rewritten, added, removed}}
    detector_version    text     NOT NULL,
    detected_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX filing_changes_prior_idx ON silver.filing_changes (prior_accession_no);

-- Paragraphs that were added, removed or rewritten (unchanged ones are only counted).
CREATE TABLE silver.section_changes (
    change_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accession_no   text     NOT NULL REFERENCES silver.filing_changes (accession_no) ON DELETE CASCADE,
    item           text     NOT NULL,
    change_type    text     NOT NULL CHECK (change_type IN ('added', 'removed', 'rewritten')),
    old_index      integer,                  -- paragraph position in the prior section
    new_index      integer,                  -- paragraph position in the new section
    old_text       text,
    new_text       text,
    similarity     numeric(5, 4)
);
CREATE INDEX section_changes_accession_idx ON silver.section_changes (accession_no, item);

-- This year's risk factors matched to last year's.
CREATE TABLE silver.risk_changes (
    accession_no   text   NOT NULL REFERENCES silver.filing_changes (accession_no) ON DELETE CASCADE,
    change_type    text   NOT NULL CHECK (change_type IN ('new', 'removed', 'rewritten', 'unchanged')),
    risk_id        bigint REFERENCES silver.risk_factors (risk_id) ON DELETE CASCADE,
    prior_risk_id  bigint REFERENCES silver.risk_factors (risk_id) ON DELETE CASCADE,
    similarity     numeric(5, 4),
    CHECK (risk_id IS NOT NULL OR prior_risk_id IS NOT NULL)
);
CREATE INDEX risk_changes_accession_idx ON silver.risk_changes (accession_no, change_type);

-- Year-over-year moves in key numbers above the thresholds in config/changes.yaml.
CREATE TABLE silver.number_moves (
    accession_no   text    NOT NULL REFERENCES silver.filing_changes (accession_no) ON DELETE CASCADE,
    metric         text    NOT NULL,          -- e.g. operating_margin, revenue_growth_yoy
    label          text    NOT NULL,
    fiscal_year    integer NOT NULL,
    value          numeric NOT NULL,          -- percent (46.78)
    prior_value    numeric NOT NULL,
    change         numeric NOT NULL,          -- percentage points
    threshold      numeric NOT NULL,
    fact_refs      text[]  NOT NULL,
    PRIMARY KEY (accession_no, metric)
);

-- ---------------------------------------------------------------- change reports
-- The LLM's explanation of one comparison. Written to audit, checked (guard: every cited id
-- exists, every number matches a fact or the cited text), then published to silver.
CREATE TABLE audit.change_reports (
    accession_no   text PRIMARY KEY,
    report         text,
    citations      jsonb,
    guard_errors   text[],
    model          text,
    prompt_version text,
    cost_usd       numeric(12, 6),
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE silver.change_reports (
    accession_no   text PRIMARY KEY REFERENCES silver.filing_changes (accession_no) ON DELETE CASCADE,
    report         text  NOT NULL,
    citations      jsonb NOT NULL,           -- local id -> what it points to (risk, paragraph, fact)
    model          text  NOT NULL,
    prompt_version text  NOT NULL,
    cost_usd       numeric(12, 6) NOT NULL DEFAULT 0,
    published_at   timestamptz NOT NULL DEFAULT now()
);
