-- The index `CallJournal.in_batch` reads by (store/calls.py): a batched call with no output yet,
-- by its request. Since A2 P4 the lookup also finds a call its batch refused or truncated (its
-- `error` set), which `inference_calls_batched_idx` (0027, `error IS NULL`) leaves out, so the
-- planner walked every batched row instead, about 570 ms a call on production's 59k; a
-- batching nightly asks once per call, and on 2026-11-30 those lookups exhausted the pool.
-- This one holds both kinds; it serves every query the old one did, which it replaces.
CREATE INDEX inference_calls_unanswered_idx ON inference_calls (request_key, id)
    WHERE batch_id IS NOT NULL AND output IS NULL;
DROP INDEX inference_calls_batched_idx;
