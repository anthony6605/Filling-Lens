-- Current company facts from the submissions API, one row per filer CIK.
-- A ticker can map to more than one CIK: a successor registrant (role 'current') and the
-- predecessor whose filings it inherits (role 'predecessor'), e.g. ExxonMobil's 2026 holding
-- company. Phase 2's ref.company snapshot (SCD2) is built from this table.
CREATE TABLE silver.companies (
    cik              char(10) PRIMARY KEY,
    ticker           text     NOT NULL,
    name             text     NOT NULL,
    sic              text,
    fiscal_year_end  char(4),                 -- MMDD from the submissions API
    role             text     NOT NULL DEFAULT 'current' CHECK (role IN ('current', 'predecessor')),
    successor_cik    char(10),
    former_names     text[]   NOT NULL DEFAULT '{}',
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX companies_ticker_idx ON silver.companies (ticker);

-- How a section was found (item heading, or the cross-reference fallback) and where it
-- starts in the document text.
ALTER TABLE silver.filing_sections
    ADD COLUMN method     text NOT NULL DEFAULT 'heading' CHECK (method IN ('heading', 'fallback')),
    ADD COLUMN char_start integer;
