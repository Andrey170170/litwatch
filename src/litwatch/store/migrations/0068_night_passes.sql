-- The pass and its item as seen by the nightly (A4 D4). The same pass can be
-- observed without an item or with different items over its lifetime.
-- Pass and work IDs are evidence even if a queue row disappears.
-- Check the night at commit, after dispatch updates step progress, to keep
-- the step-before-parent lock order of cancellation.
CREATE TABLE night_passes (
    night_id    bigint NOT NULL REFERENCES work_items (id) ON DELETE CASCADE
                DEFERRABLE INITIALLY DEFERRED,
    pass_id     bigint NOT NULL,
    work_id     bigint,
    dispatched  boolean NOT NULL,
    waited      boolean NOT NULL,
    blocked     boolean NOT NULL,
    drained     boolean NOT NULL,
    UNIQUE NULLS NOT DISTINCT (night_id, pass_id, work_id),
    CHECK (dispatched OR waited),
    CHECK (NOT blocked OR waited),
    CHECK (NOT drained OR blocked)
);
