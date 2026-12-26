-- Phase 5: Message Batches for backfills.
--
-- A backfill submits the first request of each filing's extraction (and each what-changed
-- report) as one Message Batch at half price, then writes every successful result to
-- ops.llm_cache. The ordinary pipeline steps run afterwards and find those responses in the
-- cache, so the extraction and report code is the same with or without batching.
--
-- One row per submitted batch, written before polling starts, so a run that is interrupted can
-- collect the results later (`filinglens batch collect <id>`).
CREATE TABLE ops.llm_batches (
    batch_id      text PRIMARY KEY,                  -- the API's msgbatch_... id
    task          text NOT NULL,
    n_requests    integer NOT NULL,
    status        text NOT NULL DEFAULT 'in_progress'
                  CHECK (status IN ('in_progress', 'ended', 'collected', 'canceled')),
    succeeded     integer,
    failed        integer,
    cost_usd      numeric(12, 6),
    submitted_at  timestamptz NOT NULL DEFAULT now(),
    ended_at      timestamptz,
    collected_at  timestamptz
);

-- What each request in a batch is (custom_id = request_hash), so results collected after a
-- restart are logged and cached under the right task.
CREATE TABLE ops.llm_batch_requests (
    batch_id       text NOT NULL REFERENCES ops.llm_batches (batch_id) ON DELETE CASCADE,
    request_hash   char(64) NOT NULL,
    task           text NOT NULL,
    prompt_version text NOT NULL,
    model          text NOT NULL,
    accession_no   text,
    PRIMARY KEY (batch_id, request_hash)
);

-- Each batch result is logged like any call, with its batch id (NULL for a live call).
ALTER TABLE ops.llm_calls ADD COLUMN batch_id text;
CREATE INDEX llm_calls_batch_idx ON ops.llm_calls (batch_id) WHERE batch_id IS NOT NULL;
