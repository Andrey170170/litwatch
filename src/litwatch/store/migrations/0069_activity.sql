-- Page an item's sends independently of its run. A run can span multiple chunks.
CREATE INDEX inference_calls_work ON inference_calls(work_id, id) WHERE work_id IS NOT NULL;
-- Locate the schedule-local submission day without indexing a configured zone.
CREATE INDEX work_items_submitted ON work_items(submitted_at);

-- Completing a turn can mean recording a failed result. It belongs to that
-- item alone, unlike scope which a resubmitted successor inherits.
ALTER TABLE work_items ADD COLUMN service_error text;
-- Keep the failed claim's diagnostic through recovery. It expires with the attempt.
ALTER TABLE work_attempts ADD COLUMN service_error text;
