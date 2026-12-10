CREATE SCHEMA processor;

CREATE TABLE processor.jobs (
    job_id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('small', 'large')),
    request_id text NOT NULL,
    request_payload jsonb NOT NULL CHECK (jsonb_typeof(request_payload) = 'object'),
    status text NOT NULL DEFAULT 'QUEUED',
    call_started_at timestamptz,
    result jsonb,
    error jsonb,
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (kind, request_id),
    CHECK (
        (status = 'QUEUED' AND call_started_at IS NULL AND result IS NULL AND error IS NULL)
        OR (status = 'RUNNING' AND result IS NULL AND error IS NULL)
        OR (status = 'COMPLETED' AND call_started_at IS NOT NULL
            AND result IS NOT NULL AND jsonb_typeof(result) = 'object' AND error IS NULL)
        OR (status = 'FAILED' AND result IS NULL AND error IS NOT NULL AND jsonb_typeof(error) = 'object')
    )
);

CREATE INDEX jobs_queued_order ON processor.jobs (accepted_at, job_id)
    WHERE status = 'QUEUED';
