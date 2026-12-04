-- The index a batch's identity is read by (store/calls.py, `_FIRST`): its first call's id,
-- the least id of its rows, which `CallJournal.lookup` reads for every candidate row of
-- every call of a batching step. On `inference_calls_batch_idx` (0050, `batch_id` alone) the
-- planner instead walked `inference_calls_pkey` from the table's start for the first row of the
-- batch, about 50 ms a lookup on a production copy with an open batch, against 0.1 ms through
-- the batch index. Ordered by `(batch_id, id)`, the batch's first row is its first entry, which
-- `_FIRST` asks for in that order, so no other index can answer it unsorted. It serves
-- every query the old one did (by `batch_id`: a batch's rows, its live claims, its settlement,
-- the open batches), which it replaces; the image before reads by it as well.
CREATE INDEX inference_calls_batch_first_idx ON inference_calls (batch_id, id)
    WHERE batch_id IS NOT NULL;
DROP INDEX inference_calls_batch_idx;
