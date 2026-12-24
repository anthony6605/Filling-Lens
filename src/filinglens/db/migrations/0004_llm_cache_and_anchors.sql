-- Response cache for LLM calls, keyed by (task, prompt_version, hash of the full request).
-- An unchanged input is never sent to the API twice.
CREATE TABLE ops.llm_cache (
    request_hash   char(64) PRIMARY KEY,
    task           text NOT NULL,
    prompt_version text NOT NULL,
    model          text NOT NULL,
    response_text  text NOT NULL,
    stop_reason    text,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- HTML anchor of each section's heading (from the filing's table-of-contents links), so a
-- citation can link straight to the section on sec.gov.
ALTER TABLE silver.filing_sections ADD COLUMN anchor text;
