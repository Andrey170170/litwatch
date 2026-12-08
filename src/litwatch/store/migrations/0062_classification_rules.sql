-- The membership rules a classification's memberships were derived under, beside its tree
-- (`core.classification.rules_version`: the Focus topics, their keywords and the thresholds;
-- docs/plans/a3-lanes.md, "P5, as built"). A class re-run derives them again from the stored
-- answer, no new call, when they moved; null before this column, or for one by hand, which a
-- class re-run derives again once.
ALTER TABLE classifications ADD COLUMN rules text;
