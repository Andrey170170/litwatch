-- Holds alone admit work (docs/plans/a3-lanes.md, P6): `admission` was written beside an item's
-- holds only so an image before declared work could run on a rollback, and read only for an item
-- with no `work_holds` rows, which held its admission, exclusive. Applied again on the upgrade
-- after a rollback, which adds the column back and forgets this migration ("Rolling back from
-- P6").

-- An open item with no holds (an earlier image's: open at the first upgrade, or written after a
-- rollback) holds its admission, exclusive, as it did until now.
INSERT INTO work_holds (item_id, resource, exclusive)
SELECT w.id, w.admission, true FROM work_items w
WHERE w.state <> 'ended' AND NOT EXISTS (SELECT 1 FROM work_holds h WHERE h.item_id = w.id);

-- The parents run in turns from their first claim to their end, whose holds every claim reads
-- (`store.work._ACTIVE`): by an index of their own, in place of the unique `work_items_turns`.
CREATE INDEX IF NOT EXISTS work_items_started ON work_items (id)
    WHERE turns AND state <> 'ended' AND attempts > 0;

-- With it go `work_items_admitted` (one running item per admission) and `work_items_turns`.
ALTER TABLE work_items DROP COLUMN admission;
