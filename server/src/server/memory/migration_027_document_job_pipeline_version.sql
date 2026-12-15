-- Migration 27 — the pipeline version of a queued re-read (Plan 0093 Task 14f). `pipeline_version`
-- is the version a queued re-read was made for (NULL for any other job): an ended re-read only
-- stops the planner from queueing the same source again for that same version, never for a newer
-- one. The column was first written into migration 026 after 026 had already been applied to the
-- real database, and the runner skips an applied version, so the column lives here: a database
-- built from 001 to 027 and one that ran the old 026 and then this file end with the same schema
-- (the column is the last one of `document_jobs`; the code names columns and never relies on their
-- position). Every existing job keeps NULL, which is what a job queued before this file means (no
-- version recorded). The check is the same bound the other short text columns of the table carry.
-- No transaction statements: the runner wraps this file.

ALTER TABLE document_jobs ADD COLUMN pipeline_version TEXT CHECK (pipeline_version IS NULL OR length(pipeline_version) BETWEEN 1 AND 200);
