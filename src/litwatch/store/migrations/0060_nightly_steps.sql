-- The nightly as an Orchestrator, and work routed by what it is for (docs/plans/a3-lanes.md, P3):
-- the open items an earlier image submitted, given the classes this one declares for them
-- (`core.work.DECLARED`): their lane, admission, holds and needs. Their levels, and the nightlies'
-- parents, are set as `serve` starts (`store.work.relevel`, `store.work.earlier_nightlies`),
-- which a rollback and an upgrade again reach too. Idempotent: the rollback step runs it again
-- before this image starts after a rollback (docs/plans/a3-lanes.md, "Rolling back from P3").

-- When a resubmission of a started parent wants its successor: kept apart from the parent's
-- `not_before`, its next turn's (`store.work.submit`).
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS wanted_at timestamptz;

-- A live wait (`store.work.record_wait`): no children; its parent's turn reads a predicate, and
-- what can change it makes the parent due (the night wake below).
ALTER TABLE work_waits ADD COLUMN IF NOT EXISTS live boolean NOT NULL DEFAULT false;

-- The nightly a text pass's current or latest try is for (docs/plans/a3-lanes.md, D2; NULL: billed
-- as before), and whether its next try is reserved for the night `night_id` names (`reserved`):
-- the take of its item reserves it for the night whose dispatch claims it, or leaves it unreserved
-- for no night's, the decision made once (`store.work.take`); its item's claim stamps it so
-- (`store.fulltext.decide`), and a claim that takes a lost one over keeps it. The night's tries reserved or in flight are found by it, and the
-- dispatch's passes in the base nightly's order by `fulltext_passes_dispatch`.
ALTER TABLE fulltext_passes ADD COLUMN IF NOT EXISTS night_id bigint;
ALTER TABLE fulltext_passes ADD COLUMN IF NOT EXISTS reserved boolean NOT NULL DEFAULT false;
DROP INDEX IF EXISTS fulltext_passes_night_running;
CREATE INDEX IF NOT EXISTS fulltext_passes_night_flying ON fulltext_passes (night_id)
    WHERE (state = 'running' OR reserved) AND night_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS fulltext_passes_dispatch
    ON fulltext_passes (priority, tried_at NULLS FIRST, id)
    WHERE state IN ('ready', 'awaiting_text') AND kind <> 'deep' AND job_id IS NULL;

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

-- A text pass's attempt by what its pass is for, from its priority (`core.work.pass_work`): one
-- not the owner's (automatic, or a re-run's left to the regular queue) needs no started night or
-- the night's open dispatch (`routed`), as one submitted now does; the owner's needs nothing. All
-- hold their pass, in the passes lane.
UPDATE work_items w SET
    work_class = 'fulltext/' || CASE WHEN f.priority < 0 THEN 'request'
        WHEN f.priority >= 2 THEN 'background' ELSE 'automatic' END,
    needs = CASE WHEN f.priority >= 0 THEN ARRAY['routed'] ELSE '{}' END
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

-- The night wake (docs/plans/a3-lanes.md, D2): a change that can make a night's live wait over
-- makes its parent due, in the transaction that makes it, serialized with the parent's turn on
-- its row, which reads the wait's predicate again under that lock (`store.work.release_live`).
-- What can: a text pass leaving `running` or its open states, relabelled, made the owner's,
-- given to a job or taken from one, moved to another revision or deleted (a Deep pass's changes,
-- which no live wait reads, do not); its paper dropped or revised; a text pass's item leaving
-- `running` (a try that raised keeps its pass running). Deferred to the commit, after the
-- transaction's own row locks, and once per
-- transaction. It wakes every started parent with a dispatch, running or not (a turn under way
-- waits for none of this and is woken after it), matched on columns of its own row, which the
-- update reads again once a turn holding it commits.
CREATE OR REPLACE FUNCTION litwatch_night_wake() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    woken record;
BEGIN
    IF current_setting('litwatch.night_woken', true) = txid_current()::text THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('litwatch.night_woken', txid_current()::text, true);
    FOR woken IN
        UPDATE work_items SET not_before = now()
        WHERE turns AND state <> 'ended' AND attempts > 0 AND scope ? 'dispatch'
        RETURNING kind
    LOOP
        PERFORM pg_notify('litwatch_work', woken.kind);
    END LOOP;
    RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS fulltext_passes_night_wake ON fulltext_passes;
CREATE CONSTRAINT TRIGGER fulltext_passes_night_wake
    AFTER UPDATE OF state, kind, reason, priority, job_id, paper_revision ON fulltext_passes
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN ((OLD.kind <> 'deep' OR NEW.kind <> 'deep')
        AND (OLD.state IS DISTINCT FROM NEW.state AND NEW.state <> 'running'
        OR OLD.kind IS DISTINCT FROM NEW.kind OR OLD.reason IS DISTINCT FROM NEW.reason
        OR OLD.priority IS DISTINCT FROM NEW.priority OR OLD.job_id IS DISTINCT FROM NEW.job_id
        OR OLD.paper_revision IS DISTINCT FROM NEW.paper_revision))
    EXECUTE FUNCTION litwatch_night_wake();
DROP TRIGGER IF EXISTS fulltext_passes_night_wake_gone ON fulltext_passes;
CREATE CONSTRAINT TRIGGER fulltext_passes_night_wake_gone
    AFTER DELETE ON fulltext_passes DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (OLD.kind <> 'deep')
    EXECUTE FUNCTION litwatch_night_wake();
DROP TRIGGER IF EXISTS papers_night_wake ON papers;
CREATE CONSTRAINT TRIGGER papers_night_wake
    AFTER UPDATE OF dropped, revision ON papers DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (OLD.dropped IS DISTINCT FROM NEW.dropped OR OLD.revision IS DISTINCT FROM NEW.revision)
    EXECUTE FUNCTION litwatch_night_wake();
DROP TRIGGER IF EXISTS work_items_night_wake ON work_items;
CREATE CONSTRAINT TRIGGER work_items_night_wake
    AFTER UPDATE OF state ON work_items DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.kind = 'fulltext' AND OLD.state = 'running' AND NEW.state <> 'running')
    EXECUTE FUNCTION litwatch_night_wake();
