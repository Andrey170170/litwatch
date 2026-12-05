-- Lanes (docs/specs/architecture/a3-lanes.md, "Lanes"; docs/plans/a3-lanes.md, D1): the Work gate
-- takes a work item only while its lane runs fewer items than the lane's capacity, and within
-- the lane one item at a time per admission, as before (`work_items_admitted`). Each kind's lane
-- is decided in code (`core.work.lane`) and stored on the item when it is submitted.
--
-- The capacities keep A2's behaviour while the run lock stays (A3's P1), but for text passes:
-- - nightly: the scheduled nightly (the CLI's stays in the owner lane until P3, both holding the
--   run lock throughout);
-- - owner: more than its kinds' admissions that can run at once (a job's chunk, a find, a link
--   re-check, the scheduler, a publication lookup) and the owner's commands beside them;
-- - background: a re-run's chunk and a replay's, once P3 routes them here; empty until then;
-- - passes: any four text passes at once, where they had four fixed slots by id (Deep passes
--   stay in the owner lane, one at a time, until P3 routes them by purpose);
-- - deliveries: a chosen cap of 8 integrations' turns at once, one turn each.
CREATE TABLE lanes (
    name      text PRIMARY KEY,
    capacity  integer NOT NULL CHECK (capacity > 0)
);
INSERT INTO lanes (name, capacity) VALUES
    ('nightly', 1), ('owner', 8), ('background', 2), ('passes', 4), ('deliveries', 8);

-- An item written without one (by the image before lanes, after a rollback) runs in the owner
-- lane. Taking an item locks its lane's row `FOR NO KEY UPDATE`, which a submission's key share
-- on that row does not wait for.
ALTER TABLE work_items ADD COLUMN lane text NOT NULL DEFAULT 'owner' REFERENCES lanes (name);
UPDATE work_items SET lane = CASE
        WHEN kind = 'nightly' THEN 'nightly'
        WHEN kind = 'fulltext' THEN 'passes'
        ELSE 'deliveries' END
    WHERE kind IN ('nightly', 'fulltext', 'deliver') AND state <> 'ended';
-- A text pass's item is admitted by its pass alone now (`store.fulltext`), no longer by one of
-- four slots: an open one leaves its slot. No two running items share a slot, so no two share
-- an admission along the way.
UPDATE work_items SET admission = 'fulltext:' || key WHERE kind = 'fulltext' AND state <> 'ended';
-- The running items of a lane, which every take counts.
CREATE INDEX work_items_lane_running ON work_items (lane) WHERE state = 'running';
