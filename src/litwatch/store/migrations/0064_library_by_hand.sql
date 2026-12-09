-- The library holds only what the owner saved by hand (decision 51, amended 2026-12-09): a
-- Focus grade no longer saves a paper. The papers it saved are taken out without `paper.unsaved`
-- events: no integration that acts on the library is on, and the next settle of each paper
-- finds it unsaved already.
UPDATE library SET saved = false, saved_at = NULL WHERE saved AND hand IS NULL;
