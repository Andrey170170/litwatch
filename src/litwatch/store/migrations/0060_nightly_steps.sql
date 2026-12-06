-- The nightly as an Orchestrator, and work routed by what it is for (docs/plans/a3-lanes.md, P3):
-- the open items an earlier image submitted, given the classes this one declares for them
-- (`core.work.DECLARED`): their lane, admission, holds and needs. Their levels, and the nightlies'
-- parents, are set as `serve` starts (`store.work.relevel`, `store.work.earlier_nightlies`),
-- which a rollback and an upgrade again reach too. Idempotent: the rollback step runs it again
-- before this image starts after a rollback (docs/plans/a3-lanes.md, "Rolling back from P3").

-- When a resubmission of a started parent wants its successor: kept apart from the parent's
-- `not_before`, its next turn's (`store.work.submit`).
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS wanted_at timestamptz;

-- A wait on its children's starts, not only their ends (`store.work.record_wait`): a nightly's
-- wait for the first tries of the passes it took on.
ALTER TABLE work_waits ADD COLUMN IF NOT EXISTS started boolean NOT NULL DEFAULT false;

-- A job's chunk left running by a stop, given back first, so it takes its new holds when it is
-- claimed again rather than keep the old ones.
UPDATE work_items SET state = 'pending', lease_token = NULL, lease_until = NULL,
    not_before = LEAST(not_before, now()), resubmitted = false
WHERE state = 'running' AND kind = 'job';

-- A job's chunk by its job's kind: Process jobs and digests written again in the owner's lane,
-- a digest written again under `digests`, which a nightly holds to its end; re-runs and replays
-- in the background lane, each kind under a hold of its own.
UPDATE work_items w SET
    work_class = 'job/' || j.kind,
    wanted_class = NULL,
    lane = CASE WHEN j.kind IN ('process', 'digest') THEN 'owner' ELSE 'background' END,
    admission = CASE WHEN j.kind = 'digest' THEN 'digests' ELSE 'job:' || j.kind END
FROM jobs j
WHERE w.kind = 'job' AND w.state <> 'ended' AND w.key = j.id::text;

-- A Deep pass's item by what the pass is for: the owner's request in the owner's lane, a
-- re-run's in the background, an automatic one in the passes lane. All hold `deep`.
UPDATE work_items w SET
    work_class = 'deep/' || CASE WHEN f.priority <= 0 THEN 'request'
        WHEN f.priority >= 2 THEN 'background' ELSE 'automatic' END,
    lane = CASE WHEN f.priority <= 0 THEN 'owner' WHEN f.priority >= 2 THEN 'background'
        ELSE 'passes' END
FROM fulltext_passes f
WHERE w.kind = 'deep' AND w.state <> 'ended' AND w.key = f.id::text;

-- A text pass's attempt by what its pass is for, from its priority (`core.work.pass_work`): an
-- automatic one needs its night's routing (`routed`), as one submitted now does, so an attempt
-- the image before submitted is not taken before the night that took its pass on routes it; the
-- owner's and a re-run's need nothing. All hold their pass, in the passes lane.
UPDATE work_items w SET
    work_class = 'fulltext/' || CASE WHEN f.priority < 0 THEN 'request'
        WHEN f.priority >= 2 THEN 'background' ELSE 'automatic' END,
    needs = CASE WHEN f.priority >= 0 AND f.priority < 2 THEN ARRAY['routed'] ELSE '{}' END
FROM fulltext_passes f
WHERE w.kind = 'fulltext' AND w.state <> 'ended' AND w.key = f.id::text;

-- The CLI's intake and digests commands: the intake commands hold `nightly` in the nightly lane,
-- `digests write` holds `digests`, so neither runs beside a nightly. One running when `serve`
-- stopped ends as a command stopped does (`store.work.STOPPED`), and its command submits it
-- again.
UPDATE work_items SET state = 'ended', outcome = 'failed', error = 'serve stopped while it ran',
    ended_at = now(), lease_token = NULL, lease_until = NULL, resubmitted = false
WHERE state = 'running' AND kind IN (
    'command:intake', 'command:intake-catalog', 'command:intake-archive', 'command:digests');
UPDATE work_items SET work_class = kind,
    admission = CASE WHEN kind = 'command:digests' THEN 'digests' ELSE 'nightly' END,
    lane = CASE WHEN kind = 'command:digests' THEN 'owner' ELSE 'nightly' END
WHERE state = 'pending' AND kind IN (
    'command:intake', 'command:intake-catalog', 'command:intake-archive', 'command:digests');

-- What each of them holds: its admission, exclusive, as each class above declares one hold.
DELETE FROM work_holds h USING work_items w WHERE h.item_id = w.id AND w.state <> 'ended'
    AND (w.kind IN ('job', 'deep') OR w.kind IN ('command:intake', 'command:intake-catalog',
        'command:intake-archive', 'command:digests'));
INSERT INTO work_holds (item_id, resource, exclusive)
SELECT w.id, w.admission, true FROM work_items w WHERE w.state <> 'ended'
    AND (w.kind IN ('job', 'deep') OR w.kind IN ('command:intake', 'command:intake-catalog',
        'command:intake-archive', 'command:digests'))
ON CONFLICT DO NOTHING;

-- A nightly's open records of the text passes it took on (`night_pass`, docs/plans/a3-lanes.md,
-- D2), by their pass: what a take of a text pass's attempt reads (`store.work._uncapped`), and
-- each claim, outcome and withdrawal of a pass (`store.fulltext`).
CREATE INDEX IF NOT EXISTS work_items_open_night_passes ON work_items ((scope ->> 'pass'))
    WHERE kind = 'night_pass' AND state <> 'ended';

-- A text pass's attempts by pass, latest last: the one whose failure a nightly's retry of failed
-- passes reads (`store.fulltext.retry_failed`), each attempt keeping the night it worked for.
CREATE INDEX IF NOT EXISTS work_items_text_attempts ON work_items (key, id) WHERE kind = 'fulltext';
