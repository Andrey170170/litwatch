-- The settle queue (docs/plans/a3-lanes.md, "A settle queue for taxonomy edits", P4): a taxonomy
-- edit commits at once and leaves the papers it reaches here, each once, with the classes it
-- reached them through (a second edit merges its classes in); the `settle` work item settles
-- them in chunks, in id order, deleting each chunk's rows in the unit that settles it. A class
-- is re-sorting while a row names it.
CREATE TABLE settle_queue (
    paper_id   text PRIMARY KEY REFERENCES papers (id) ON DELETE CASCADE,
    classes    text[] NOT NULL,
    queued_at  timestamptz NOT NULL DEFAULT now()
);
