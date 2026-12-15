-- A4 P2. Execution still reads the original queue columns. A claim is counted even
-- when its writer predates telemetry. The difference from recorded_attempts is a gap,
-- distinct from an expired detail. Never infer historical failures from attempts.
ALTER TABLE work_items
    ADD COLUMN progress jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN progress_at timestamptz,
    ADD COLUMN harvested text[],  -- distinct paper IDs while an intake step can resume
    ADD COLUMN queued_at timestamptz,
    ADD COLUMN eligible_at timestamptz,
    ADD COLUMN active_since timestamptz,
    ADD COLUMN provider_until timestamptz,
    ADD COLUMN wait_reason text,
    ADD COLUMN attempt_outcome text,
    ADD COLUMN consecutive_failures integer NOT NULL DEFAULT 0,
    ADD COLUMN failure_since timestamptz,
    ADD COLUMN archive_since timestamptz,
    ADD COLUMN recovered_at timestamptz,
    ADD COLUMN recorded_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN failures integer NOT NULL DEFAULT 0,
    ADD COLUMN interruptions integer NOT NULL DEFAULT 0,
    ADD COLUMN queue_seconds double precision NOT NULL DEFAULT 0,
    ADD COLUMN running_seconds double precision NOT NULL DEFAULT 0;

CREATE TABLE work_attempts (
    work_id bigint NOT NULL REFERENCES work_items (id) ON DELETE CASCADE,
    attempt integer NOT NULL,
    queued_at timestamptz,
    due_at timestamptz NOT NULL,
    eligible_at timestamptz NOT NULL,
    admitted_after text,
    started_at timestamptz NOT NULL,
    batch_until timestamptz,
    provider_until timestamptz,  -- last deadline observed by a renewal
    run_id bigint,              -- the run linked during this claim
    ended_at timestamptz,
    outcome text,
    reason text,
    next_at timestamptz,
    freed_lane text,
    PRIMARY KEY (work_id, attempt)
);
CREATE INDEX work_attempts_ended ON work_attempts (ended_at) WHERE ended_at IS NOT NULL;
CREATE INDEX work_attempts_freed ON work_attempts (freed_lane, ended_at DESC)
    WHERE freed_lane IS NOT NULL;
-- A release bounds how long the next item has been eligible. No walk of past work.
ALTER TABLE work_holds ADD COLUMN released_at timestamptz;
CREATE INDEX work_holds_released ON work_holds (resource, released_at DESC)
    WHERE released_at IS NOT NULL;

-- The worker reports an actual batch wait with its lease renewal. Eligibility
-- for batching alone says nothing about whether the worker is making progress.
CREATE FUNCTION work_deadline(w work_items) RETURNS timestamptz LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN w.state = 'running' THEN CASE
        WHEN w.provider_until IS NOT NULL THEN w.provider_until
        WHEN w.kind IN ('deep','command:deep') THEN (
            SELECT max(f.lease_until) FROM fulltext_passes f
            WHERE f.kind = 'deep' AND f.state = 'running'
                AND (w.kind = 'command:deep' OR f.id::text = w.key)
                AND EXISTS (SELECT 1 FROM deep_attempts d WHERE d.pass_id = f.id
                    AND d.job_id IS NOT NULL AND d.ended_at IS NULL))
    END END
$$;

-- Use the same rule when displaying an incident and recording its recovery.
CREATE FUNCTION work_stalled(w work_items, observed timestamptz) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN w.state = 'running' AND
        greatest(coalesce(w.active_since, w.started_at), w.progress_at) <= observed - interval '15 minutes'
        THEN coalesce(work_deadline(w) + CASE WHEN w.provider_until IS NOT NULL AND w.kind <> 'links'
            THEN interval '30 minutes' ELSE interval '0' END <= observed, true)
        ELSE false END
$$;

CREATE INDEX runs_work ON runs(work_id,id) WHERE work_id IS NOT NULL;

-- An archive-only streak has a separate grace period for repeated checks.
CREATE FUNCTION work_failure(w work_items, observed timestamptz) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN w.consecutive_failures >= 2 AND w.archive_since = w.failure_since THEN
                CASE WHEN w.archive_since <= observed - interval '30 minutes' THEN 'archive' END
           WHEN w.consecutive_failures >= 3 THEN 'failures' END
$$;

-- Observe transitions under the queue's own claim checks. This also covers commands
-- retired in bulk, progress committed by a step and a P1 writer during rollback.
-- P1 never increments recorded_attempts or supplies a reason for giving an item back.
CREATE OR REPLACE FUNCTION work_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    at_time timestamptz := clock_timestamp();
    queued timestamptz;
    freed text;
    resolves boolean;
BEGIN
    IF NEW.state = 'ended' THEN
        NEW.harvested := NULL;
    END IF;
    IF NEW.state = 'running' AND OLD.state = 'pending' THEN
        IF NEW.recorded_attempts > OLD.recorded_attempts THEN
            queued := CASE WHEN OLD.attempts = 0 THEN OLD.submitted_at ELSE OLD.queued_at END;
            INSERT INTO work_attempts (work_id, attempt, queued_at, due_at, eligible_at, admitted_after,
                                       started_at, batch_until)
            VALUES (NEW.id, NEW.attempts, queued, OLD.not_before, NEW.eligible_at, NEW.wait_reason,
                    NEW.started_at, NEW.batch_until);
            NEW.queue_seconds := OLD.queue_seconds +
                greatest(0, extract(epoch FROM NEW.started_at - queued));
            NEW.active_since := coalesce(OLD.active_since, NEW.started_at);
        END IF;
        NEW.provider_until := NULL;
        NEW.wait_reason := NULL;
        NEW.attempt_outcome := NULL;
        RETURN NEW;
    END IF;

    IF NEW.state = 'running' AND NEW.provider_until IS NOT NULL
       AND NEW.provider_until IS DISTINCT FROM OLD.provider_until THEN
        UPDATE work_attempts SET provider_until = NEW.provider_until
        WHERE work_id = NEW.id AND attempt = NEW.attempts AND ended_at IS NULL;
    END IF;

    IF OLD.state = 'running' AND NEW.state <> 'running' THEN
        at_time := coalesce(NEW.ended_at, at_time);
        -- Only a P1 writer releases a tracked claim without an outcome.
        IF NEW.attempt_outcome IS NULL THEN
            NEW.attempt_outcome := 'interrupted';
            NEW.wait_reason := 'older_writer';
        END IF;
        NEW.provider_until := NULL;
        IF NEW.state = 'pending' THEN
            NEW.queued_at := at_time;
        END IF;
        IF OLD.batch_until IS NULL AND
            (SELECT count(*) FROM work_items WHERE state = 'running'
                AND lane = OLD.lane AND batch_until IS NULL)
            >= (SELECT capacity FROM lanes WHERE name = OLD.lane) THEN
            freed := OLD.lane;
        END IF;
        IF NEW.state = 'ended' OR NOT OLD.turns THEN
            UPDATE work_holds SET released_at = at_time WHERE item_id = NEW.id;
        END IF;
        UPDATE work_attempts SET ended_at = at_time, outcome = NEW.attempt_outcome,
            reason = NEW.wait_reason, freed_lane = freed, run_id = OLD.run_id,
            next_at = CASE WHEN NEW.state = 'pending' THEN NEW.not_before END
        WHERE work_id = NEW.id AND attempt = OLD.attempts AND ended_at IS NULL;
        IF FOUND THEN
            NEW.running_seconds := OLD.running_seconds +
                greatest(0, extract(epoch FROM at_time - OLD.started_at));
            IF NEW.attempt_outcome = 'interrupted' THEN
                NEW.interruptions := OLD.interruptions + 1;
            ELSIF NEW.attempt_outcome IN ('retry', 'failed') THEN
                NEW.failures := OLD.failures + 1;
                NEW.consecutive_failures := OLD.consecutive_failures + 1;
                NEW.failure_since := coalesce(OLD.failure_since, at_time);
                IF NEW.wait_reason = 'archive' THEN
                    NEW.archive_since := coalesce(OLD.archive_since, at_time);
                ELSE
                    NEW.archive_since := NULL;
                END IF;
            END IF;
        END IF;
        -- A new lease or a heartbeat alone is no evidence of progress.
        IF NEW.attempt_outcome IS DISTINCT FROM 'interrupted' THEN
            NEW.active_since := NULL;
        END IF;
    END IF;

    IF NEW.progress_at > coalesce(OLD.progress_at, '-infinity')
        OR NEW.outcome = 'done' OR NEW.attempt_outcome = 'turn'
        OR (NEW.attempt_outcome = 'wait' AND NEW.wait_reason IN ('turn', 'poll', 'schedule')) THEN
        -- A result proves activity, but the attempt can still fail. Count
        -- consecutive failed attempts until success or a live alarm is
        -- resolved by fresh results. A repeated pass scan only ends a stall.
        resolves := NEW.state <> 'running';
        IF work_failure(OLD, at_time) IS NOT NULL THEN
            IF resolves OR NEW.kind <> 'nightly:passes' OR NEW.progress IS DISTINCT FROM OLD.progress THEN
                NEW.recovered_at := at_time;
                resolves := true;
            END IF;
        ELSIF (OLD.state = 'running' AND OLD.started_at >= OLD.eligible_at + interval '5 minutes'
                AND (OLD.recovered_at IS NULL OR OLD.recovered_at < OLD.started_at))
            OR work_stalled(OLD, at_time) THEN
            NEW.recovered_at := at_time;
        END IF;
        IF resolves THEN
            NEW.consecutive_failures := 0;
            NEW.failure_since := NULL;
            NEW.archive_since := NULL;
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER work_transition BEFORE UPDATE OF state, progress_at, provider_until ON work_items
    FOR EACH ROW EXECUTE FUNCTION work_transition();
