-- The nightly as an Orchestrator, and work routed by what it is for (docs/plans/a3-lanes.md, P3):
-- the open items an earlier image submitted, given the classes this one declares for them
-- (`core.work.DECLARED`): their lane, admission, holds and needs. Their levels, and the nightlies'
-- parents, are set as `serve` starts (`store.work.relevel`, `store.work.earlier_nightlies`),
-- which a rollback and an upgrade again reach too. Idempotent: the rollback step runs it again
-- before this image starts after a rollback (docs/plans/a3-lanes.md, "Rolling back from P3").

-- When a resubmission of a started parent wants its successor: kept apart from the parent's
-- `not_before`, its next turn's (`store.work.submit`).
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS wanted_at timestamptz;

-- The night's batch deadline a text pass's try runs to (docs/plans/a3-lanes.md, D2; NULL: normal
-- calls): decided as the take admits it (`store.work.take`), outside the passes lane's capacity,
-- and read by its Worker.
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS batch_until timestamptz;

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

-- A text pass's attempt by what its pass is for, from its priority (`core.work.pass_work`). All
-- hold their pass, in the passes lane.
UPDATE work_items w SET
    work_class = 'fulltext/' || CASE WHEN f.priority < 0 THEN 'request'
        WHEN f.priority >= 2 THEN 'background' ELSE 'automatic' END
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

-- The line of pending items, in the order a claim takes them (`store.work.take`): a claim walks
-- it from its head and stops at the first item it may admit.
CREATE INDEX IF NOT EXISTS work_items_line ON work_items (level, priority, not_before, id)
    WHERE state = 'pending';

-- What each run's judging steps took on, one row per paper (and topic, for grading), with how
-- its latest try there ended (docs/plans/a3-lanes.md, D8): written in the unit that records the
-- result, so a lost connection cannot drop it, and once per paper however often a step is tried
-- again; `retried` when an earlier night's failure of the step on the paper's text stood as the
-- night took it on, which the share leaves out. The nightly decides from it whether its judging
-- held.
CREATE TABLE IF NOT EXISTS judged (
    run_id    bigint NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    step      text NOT NULL,
    paper_id  text NOT NULL,
    topic     text NOT NULL DEFAULT '',
    failed    boolean NOT NULL,
    retried   boolean NOT NULL DEFAULT false,
    PRIMARY KEY (run_id, step, paper_id, topic)
);

-- A re-run's papers it left to a started night, still to grade or classify there, which it looks
-- at again once the night's grade step has ended, and those whose grading a topic edit made stale
-- (`jobs.reruns.work`, docs/plans/a3-lanes.md, P3).
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS deferred jsonb NOT NULL DEFAULT '[]';

-- When a text pass's attempt began (`store.fulltext.claim`): its first claim's time, kept as the
-- attempt is taken over once its claim lapsed and as it is given back to make its calls normal,
-- cleared as it ends (written, failed, awaiting its text, given back otherwise); `tried_at` stays
-- the latest claim's. The digests' drain reads it (`store.digests.waiting_passes`). Run again
-- after a rollback, which this column's writes do not see, a running pass's attempt is taken to
-- have begun with its claim, and the others have none.
ALTER TABLE fulltext_passes ADD COLUMN IF NOT EXISTS attempt_at timestamptz;
UPDATE fulltext_passes SET attempt_at = CASE WHEN state = 'running' THEN tried_at END
    WHERE attempt_at IS NOT NULL;
