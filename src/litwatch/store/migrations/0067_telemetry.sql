-- A session left open marks a possible gap. A batch identifier covers both the
-- observations and their counters if a client loses the commit acknowledgement.
CREATE TABLE telemetry_sessions (
    id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL,
    ended_at timestamptz,
    interrupted boolean NOT NULL DEFAULT false,
    dropped bigint NOT NULL DEFAULT 0
);
CREATE TABLE telemetry_flushes (
    id uuid PRIMARY KEY,
    written_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX telemetry_flushes_age ON telemetry_flushes(written_at);

CREATE TABLE gate_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL,
    gate text NOT NULL,
    operation text NOT NULL,
    outcome text NOT NULL,
    duration_ms double precision NOT NULL,
    work_id bigint,
    attempt integer,
    request_id uuid,
    system_name text,
    detail jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX gate_events_expiry ON gate_events(expires_at);
CREATE INDEX gate_events_work ON gate_events(work_id,at DESC) WHERE work_id IS NOT NULL;
CREATE INDEX gate_events_gate ON gate_events(gate,at DESC);
CREATE INDEX gate_events_time ON gate_events(at DESC);
CREATE INDEX gate_events_request ON gate_events(request_id) WHERE request_id IS NOT NULL;

-- One row per occupied latency bucket. Counts are disjoint, not cumulative.
CREATE TABLE gate_hourly (
    hour timestamptz NOT NULL,
    gate text NOT NULL,
    operation text NOT NULL,
    outcome text NOT NULL,
    bucket_ms integer NOT NULL,
    n bigint NOT NULL,
    total_ms double precision NOT NULL,
    max_ms double precision NOT NULL,
    bounded_ms double precision NOT NULL,
    share_ms double precision NOT NULL,
    checkout_ms double precision NOT NULL,
    lock_ms double precision NOT NULL,
    queue_ms double precision NOT NULL,
    peak_depth integer NOT NULL,
    queued_count bigint NOT NULL DEFAULT 0,
    eligible_ms double precision NOT NULL DEFAULT 0,
    details bigint NOT NULL DEFAULT 0,
    expired bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (hour,gate,operation,outcome,bucket_ms)
);

-- A committed claim can outlive the process collecting it. This partial index is
-- the backlog of claims yet to enter the permanent statistics.
ALTER TABLE work_attempts ADD COLUMN summarized boolean NOT NULL DEFAULT false;
CREATE INDEX work_attempts_unsummarized ON work_attempts(ended_at)
    WHERE ended_at IS NOT NULL AND NOT summarized;
CREATE INDEX telemetry_sessions_open ON telemetry_sessions(started_at) WHERE ended_at IS NULL;
