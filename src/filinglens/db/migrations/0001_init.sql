-- FilingLens initial schema. See docs/DATA_MODEL.md.
-- Tables owned by dbt (ref.company snapshot, gold models) are not created here.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS audit;
CREATE SCHEMA IF NOT EXISTS gold;
CREATE SCHEMA IF NOT EXISTS ref;
CREATE SCHEMA IF NOT EXISTS ops;

-- ---------------------------------------------------------------- bronze
CREATE TABLE bronze.filing_manifest (
    accession_no  text PRIMARY KEY,               -- e.g. 0000320193-24-000123
    cik           char(10)    NOT NULL,           -- 10 digits, leading zeros
    form          text        NOT NULL,           -- 10-K, 10-K/A, 10-Q, 8-K, ...
    filed_at      date        NOT NULL,
    report_date   date,
    primary_doc   text,
    items         text[],                         -- 8-K item codes, e.g. {2.02,9.01}
    object_key    text,                           -- bronze/filings/<cik>/<accession>/<doc>
    sha256        char(64),
    fetched_at    timestamptz,
    status        text        NOT NULL DEFAULT 'listed'
                  CHECK (status IN ('listed', 'downloaded', 'parsed', 'failed')),
    error         text,
    listed_at     timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX filing_manifest_cik_form_idx ON bronze.filing_manifest (cik, form, filed_at DESC);
CREATE INDEX filing_manifest_status_idx ON bronze.filing_manifest (status);

-- ---------------------------------------------------------------- silver
CREATE TABLE silver.filing_sections (
    section_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accession_no   text     NOT NULL REFERENCES bronze.filing_manifest (accession_no),
    cik            char(10) NOT NULL,
    form           text     NOT NULL,
    fiscal_year    integer,
    fiscal_period  text CHECK (fiscal_period IN ('FY', 'Q1', 'Q2', 'Q3', 'Q4')),
    item           text     NOT NULL,             -- 1, 1A, 7, 7A, ...
    title          text,
    text           text     NOT NULL,
    char_count     integer  NOT NULL,
    text_hash      char(64) NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (accession_no, item)
);
CREATE INDEX filing_sections_cik_fy_idx ON silver.filing_sections (cik, fiscal_year, item);

CREATE TABLE silver.chunks (
    chunk_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    section_id     bigint   NOT NULL REFERENCES silver.filing_sections (section_id) ON DELETE CASCADE,
    ordinal        integer  NOT NULL,
    text           text     NOT NULL,
    token_count    integer  NOT NULL,
    char_start     integer  NOT NULL,
    char_end       integer  NOT NULL,
    embedding      vector(384),                   -- dims of the configured embedding model
    -- copied filter columns so vector search can filter before ranking
    accession_no   text     NOT NULL,
    cik            char(10) NOT NULL,
    fiscal_year    integer,
    fiscal_period  text,
    form           text     NOT NULL,
    item           text     NOT NULL,
    UNIQUE (section_id, ordinal)
);
CREATE INDEX chunks_embedding_hnsw_idx ON silver.chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_cik_fy_idx ON silver.chunks (cik, fiscal_year);

CREATE TABLE silver.financial_facts (
    cik            char(10) NOT NULL,
    concept        text     NOT NULL,             -- e.g. us-gaap:Revenues
    unit           text     NOT NULL,             -- USD, shares, USD/shares
    value          numeric  NOT NULL,
    period_start   date,                          -- NULL for instant facts
    period_end     date     NOT NULL,
    is_instant     boolean  NOT NULL,
    fiscal_year    integer,
    fiscal_period  text,
    accession_no   text     NOT NULL,
    filed_at       date     NOT NULL,
    form           text,
    loaded_at      timestamptz NOT NULL DEFAULT now()
);
-- Dedup key: (cik, concept, unit, period_start, period_end), keeping the latest filing.
-- NULLS NOT DISTINCT so instant facts (period_start NULL) also dedupe.
CREATE UNIQUE INDEX financial_facts_natural_key
    ON silver.financial_facts (cik, concept, unit, period_start, period_end) NULLS NOT DISTINCT;
CREATE INDEX financial_facts_cik_fy_idx ON silver.financial_facts (cik, fiscal_year, concept);

CREATE TABLE silver.risk_factors (
    risk_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accession_no   text     NOT NULL REFERENCES bronze.filing_manifest (accession_no),
    cik            char(10) NOT NULL,
    fiscal_year    integer,
    title          text     NOT NULL,
    category       text     NOT NULL CHECK (category IN (
                       'macro', 'competition', 'regulatory', 'legal', 'supply_chain',
                       'cyber', 'financial', 'operational', 'esg', 'other')),
    summary        text     NOT NULL,
    chunk_ids      bigint[] NOT NULL,
    prompt_version text     NOT NULL,
    model          text     NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX risk_factors_cik_fy_idx ON silver.risk_factors (cik, fiscal_year);

-- ---------------------------------------------------------------- ops
CREATE TABLE ops.llm_calls (
    call_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts             timestamptz NOT NULL DEFAULT now(),
    task           text     NOT NULL CHECK (task IN (
                       'route', 'extract_risks', 'explain_changes', 'answer', 'judge')),
    model          text     NOT NULL,
    prompt_version text     NOT NULL,
    input_tokens   integer  NOT NULL DEFAULT 0,
    output_tokens  integer  NOT NULL DEFAULT 0,
    cost_usd       numeric(12, 6) NOT NULL DEFAULT 0,
    latency_ms     integer,
    status         text     NOT NULL,             -- ok | error | refused_budget | cache_hit
    cache_hit      boolean  NOT NULL DEFAULT false,
    accession_no   text,
    request_hash   char(64) NOT NULL,
    error          text
);
CREATE INDEX llm_calls_ts_idx ON ops.llm_calls (ts);
CREATE INDEX llm_calls_cache_idx ON ops.llm_calls (task, prompt_version, request_hash);

CREATE TABLE ops.answers (
    answer_id      uuid PRIMARY KEY,
    ts             timestamptz NOT NULL DEFAULT now(),
    question       text     NOT NULL,
    route          text,
    companies      text[],
    fiscal_years   integer[],
    chunk_ids      bigint[],
    fact_refs      text[],
    answer         text,
    citations      jsonb,
    guard_passed   boolean,
    latency_ms     integer
);

CREATE TABLE ops.feedback (
    feedback_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    answer_id      uuid     NOT NULL REFERENCES ops.answers (answer_id),
    rating         smallint NOT NULL CHECK (rating IN (-1, 1)),
    comment        text,
    ts             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.pipeline_runs (
    run_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dag_id         text     NOT NULL,
    task_id        text     NOT NULL,
    run_key        text,                          -- Airflow run_id or a CLI marker
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    rows_in        integer,
    rows_out       integer,
    rows_rejected  integer,
    status         text     NOT NULL CHECK (status IN ('running', 'success', 'failed', 'blocked')),
    detail         jsonb
);
CREATE INDEX pipeline_runs_dag_idx ON ops.pipeline_runs (dag_id, task_id, started_at DESC);
