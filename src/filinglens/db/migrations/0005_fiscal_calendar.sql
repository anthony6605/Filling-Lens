-- Phase 2: the fiscal calendar each company actually reported, built from its XBRL facts by
-- filinglens.pipeline.xbrl (a 10-K's period end is a fiscal-year end, a 10-Q's a quarter end).
-- Owned by Python, not dbt: dbt models read it as a source.
CREATE TABLE ref.fiscal_calendar (
    cik            char(10) NOT NULL,
    fiscal_year    integer  NOT NULL,
    fiscal_period  text     NOT NULL CHECK (fiscal_period IN ('FY', 'Q1', 'Q2', 'Q3')),
    period_start   date     NOT NULL,
    period_end     date     NOT NULL,
    PRIMARY KEY (cik, fiscal_year, fiscal_period),
    CHECK (period_start <= period_end)
);
CREATE INDEX fiscal_calendar_end_idx ON ref.fiscal_calendar (cik, period_end);

-- Labels a fact can carry: FY, Q1-Q4 (Q4 only when a company reports the quarter on its own),
-- or NULL for other lengths (year-to-date, trailing) and periods outside the calendar.
ALTER TABLE silver.financial_facts
    ADD CONSTRAINT financial_facts_fiscal_period_check
    CHECK (fiscal_period IS NULL OR fiscal_period IN ('FY', 'Q1', 'Q2', 'Q3', 'Q4'));
CREATE INDEX financial_facts_period_idx
    ON silver.financial_facts (cik, fiscal_period, fiscal_year) WHERE fiscal_period IS NOT NULL;
