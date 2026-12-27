-- Phase 6: OpenLineage events from Airflow (D-054).
--
-- Airflow's OpenLineage provider posts one event when a task or DAG run starts and one when it
-- ends (COMPLETE, FAIL or ABORT) to POST /api/v1/lineage. Each event is stored as received
-- (payload), with the fields the lineage graph needs pulled out. A resent event (same run,
-- job, type and time) is ignored. Events older than LINEAGE_RETENTION_DAYS (30) are deleted.

CREATE TABLE ops.lineage_events (
    event_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          uuid        NOT NULL,
    event_type      text        NOT NULL
                    CHECK (event_type IN ('START', 'RUNNING', 'COMPLETE', 'ABORT', 'FAIL', 'OTHER')),
    event_time      timestamptz NOT NULL,
    job_namespace   text        NOT NULL,
    job_name        text        NOT NULL,              -- <dag_id>.<task_id>, or <dag_id>
    parent_job_name text,                              -- the DAG of a task event; NULL for a DAG
    inputs          jsonb       NOT NULL DEFAULT '[]', -- [{namespace, name}]
    outputs         jsonb       NOT NULL DEFAULT '[]',
    payload         jsonb       NOT NULL,
    received_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, job_name, event_type, event_time)
);
CREATE INDEX lineage_events_job_idx ON ops.lineage_events (job_name, event_time DESC);
CREATE INDEX lineage_events_time_idx ON ops.lineage_events (event_time);
