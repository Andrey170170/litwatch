-- Turns (docs/specs/architecture/a3-lanes.md, "The Orchestrator"; docs/plans/a3-lanes.md, P2): a
-- parent item, run in turns by an Orchestrator, submits its steps as child items (`parent_id`)
-- and waits on them between turns, pending with no lease.
--
-- `turns` marks a parent: from its first take to its end it holds its admission, between turns
-- too, so a second parent of that admission waits for it, while its children run under
-- admissions of their own. It counts against its lane only while a turn runs.
ALTER TABLE work_items ADD COLUMN turns boolean NOT NULL DEFAULT false;
-- A turn reads its parent's children; the unit that ends a child finds its parent by its row.
CREATE INDEX work_items_parent ON work_items (parent_id) WHERE parent_id IS NOT NULL;
-- The parents holding their admission, which every take reads: one per admission, whichever
-- process claimed it, as `work_items_admitted` keeps one running item, so a claim that raced a
-- parent's first one fails here even once that parent is pending again between turns. A
-- parent's admission is for parents alone: this keeps a claim from racing another parent's.
CREATE UNIQUE INDEX work_items_turns ON work_items (admission)
    WHERE turns AND state <> 'ended' AND attempts > 0;

-- A parent's waits, each named in its body and recorded when first reached, on the set of its
-- children `children` (a child's successor takes its place), until they have all ended or
-- `deadline` passes. A wait is released once, under the parent's row lock, recording how
-- things stood then (`released`): by its children, once every one has ended, in the unit that
-- ends the last of them or the turn that finds them ended; by its deadline, in the parent's own
-- turn past it, with the children still open then (`left_open`) and those of them running then
-- (`in_flight`). Replayed, a turn reads the same answer from it. A parent waits on one wait at
-- a time: its current one, unreleased.
CREATE TABLE work_waits (
    parent_id    bigint NOT NULL REFERENCES work_items (id),
    name         text NOT NULL,
    children     bigint[] NOT NULL,
    deadline     timestamptz,
    waited_at    timestamptz NOT NULL DEFAULT now(),
    released     text CHECK (released IN ('children', 'deadline')),
    released_at  timestamptz,
    left_open    bigint[] NOT NULL DEFAULT '{}',
    in_flight    bigint[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (parent_id, name),
    CHECK ((released IS NULL) = (released_at IS NULL))
);
CREATE UNIQUE INDEX work_waits_current ON work_waits (parent_id) WHERE released IS NULL;
