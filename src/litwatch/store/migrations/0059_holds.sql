-- Declared work (docs/plans/a3-lanes.md, "Declared work", P7): each class of work declares its
-- lane, its level, what it holds while it runs and what it needs (`core.work.DECLARED`), and an
-- item carries them from its submission.
--
-- `work_class` names its class (NULL on rows the image before this writes); `level` orders due
-- items before `priority` does (`core.work.Level`); `needs` names the conditions that must hold
-- before it is admitted (`store.work.NEEDS`). `wanted_class` is the class a resubmission asked
-- for while it ran, which its successor, or the item itself once it is pending again, takes.
ALTER TABLE work_items ADD COLUMN work_class text;
ALTER TABLE work_items ADD COLUMN wanted_class text;
ALTER TABLE work_items ADD COLUMN level smallint NOT NULL DEFAULT 0;
ALTER TABLE work_items ADD COLUMN needs text[] NOT NULL DEFAULT '{}';
-- The open items' levels, as their classes declare them: the nightly's work at the nightly's,
-- a re-run's passes at background's, and the automatic passes at the nightly's.
UPDATE work_items SET level = CASE
        WHEN kind IN ('nightly', 'command:nightly', 'deliver') THEN 1
        WHEN kind = 'deep' THEN LEAST(GREATEST(priority, 0), 2)
        WHEN kind = 'fulltext' THEN CASE WHEN priority < 0 THEN 0 WHEN priority < 2 THEN 1 ELSE 2 END
        ELSE 0 END
    WHERE state <> 'ended';

-- What each item holds while it runs, written with the item: one row per resource, exclusive
-- or shared. An exclusive hold conflicts with any other hold on its resource, a shared one only
-- with an exclusive one. A running item holds its rows, and so does a parent run in turns from
-- its first claim to its end. An item with no rows holds its `admission` exclusive: the rows
-- written before this, and those the image before it writes after a rollback. `admission` is
-- still written, the item's first exclusive hold, or one unique to it when it holds none.
CREATE TABLE work_holds (
    item_id    bigint NOT NULL REFERENCES work_items (id) ON DELETE CASCADE,
    resource   text NOT NULL,
    exclusive  boolean NOT NULL,
    PRIMARY KEY (item_id, resource)
);
-- Every claim looks up who holds each resource its item would.
CREATE INDEX work_holds_resource ON work_holds (resource);

-- The claim lock: each claim takes this one row's lock to its commit, so claims run one at a
-- time and a hold is never won twice (`store.work.take`). It replaces the lane row's lock.
CREATE TABLE work_claims (
    one  boolean PRIMARY KEY DEFAULT true CHECK (one)
);
INSERT INTO work_claims DEFAULT VALUES;
