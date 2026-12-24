-- Prompt-cache token counts, needed to price requests and to apply Haiku 5.5's
-- long-context tier (its threshold counts cache reads and writes).
ALTER TABLE ops.llm_calls
    ADD COLUMN cache_creation_input_tokens integer NOT NULL DEFAULT 0,
    ADD COLUMN cache_read_input_tokens     integer NOT NULL DEFAULT 0;

-- Shared rate limiters. One row per limiter (e.g. 'sec'); `next_slot` is the earliest time
-- the next request may start. Every process reserves slots here, so the limit holds across
-- Airflow tasks, containers and CLI runs.
CREATE TABLE ops.rate_limits (
    name       text PRIMARY KEY,
    next_slot  timestamptz NOT NULL
);
