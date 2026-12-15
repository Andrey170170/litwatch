-- Page an item's sends independently of its run. A run can span multiple chunks.
CREATE INDEX inference_calls_work ON inference_calls(work_id, id) WHERE work_id IS NOT NULL;
-- Locate the schedule-local submission day without indexing a configured zone.
CREATE INDEX work_items_submitted ON work_items(submitted_at);
