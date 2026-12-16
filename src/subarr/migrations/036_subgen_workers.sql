-- 036_subgen_workers.sql
--
-- #674 / #679: storage for multiple subgen workers.
--
-- pending_queue records which worker owns a submitted job, how many times
-- it has been handed off, which worker handed it off, and the worker
-- generation it was submitted at. subs_generated records the worker that
-- took the job and its generation. subgen_worker_state holds the per-worker
-- generation counter and the last good capabilities blob.
--
-- Every new column is nullable or defaulted so existing single-worker rows
-- keep their current values.

ALTER TABLE pending_queue ADD COLUMN worker_id TEXT;
ALTER TABLE pending_queue ADD COLUMN handoff_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE pending_queue ADD COLUMN handed_off_from TEXT;
ALTER TABLE pending_queue ADD COLUMN submitted_generation INTEGER;
ALTER TABLE subs_generated ADD COLUMN worker_id TEXT;
ALTER TABLE subs_generated ADD COLUMN submitted_generation INTEGER;

CREATE TABLE IF NOT EXISTS subgen_worker_state (
    worker_id    TEXT PRIMARY KEY,
    generation   INTEGER NOT NULL DEFAULT 0,
    caps_json    TEXT,
    caps_saved_at REAL
);
