-- Migration 26 — the document loading queue and the document date (Plan 0093 Task 1, ADR 0043
-- decisions 8 and 9). `document_jobs` is one file waiting to be read, being read, read and waiting
-- for the owner's approval, or ended: `state` walks queued, reading, read, approved and ends as
-- stored, refused or cancelled; the three ending states are final. `file_name` is the original name,
-- kept only to suggest a title: a live job must have it, and ending a job erases it, with its title
-- and document date, in the same transaction that deletes its units (a finished job keeps the hash,
-- the counts, the state, the reason and the times, no personal text). A partial unique index makes
-- the same file unique among the live jobs (a finished job frees it). `refusal_reason` holds one of
-- the closed Spanish reasons (the code checks the set; the table only bounds the length, as 023 to
-- 025 do), and a refused job must have one (a cancelled job may carry one too). `read_now` is the
-- owner's mark «read this one now» (`docs queue --now`, written while the server runs): the worker
-- reads a heavy job outside its night window only when it is 1. `storing` is the server's claim on
-- an approved job it is about to store (1 from before it writes anything irreversible until the job
-- ends): the owner's cancel refuses a claimed job, so a cancel can never lose the race with the
-- deletion of the source a re-read replaces; a restart clears a claim a crash left. `stored_source_id` is the source the server wrote for the job,
-- set in the same transaction that writes it: after a crash it tells the job's own source from another
-- source that happens to hold the same bytes. An approved job has
-- the title and level the owner approved; `document_date` is the date the document is about, an ISO
-- day or NULL. `document_job_units` is the text of each unit (a page, a minute, a sheet) read so
-- far, so a reading that a restart interrupted goes on from the last unit; it is the job's text and
-- goes with the job (CASCADE) and is deleted when the job ends. `replaces_source_id` names the
-- source a re-read or an approved new version replaces; deleting that source keeps the job.
-- `document_sources` gains `document_date` as an `ADD COLUMN` (the cheapest form, ADR 0038): every
-- existing row keeps NULL. No transaction statements: the runner wraps this file.

CREATE TABLE document_jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    file_sha256         TEXT NOT NULL CHECK (length(file_sha256) = 64),
    file_name           TEXT CHECK (file_name IS NULL OR length(file_name) BETWEEN 1 AND 255),
    format              TEXT NOT NULL CHECK (
        format IN ('md', 'txt', 'pdf', 'docx', 'xlsx', 'csv', 'image', 'audio', 'video')
    ),
    lane                TEXT NOT NULL CHECK (lane IN ('light', 'heavy')),
    suggested_level     TEXT NOT NULL CHECK (suggested_level IN ('normal', 'sensitive')),
    state               TEXT NOT NULL DEFAULT 'queued' CHECK (
        state IN ('queued', 'reading', 'read', 'approved', 'stored', 'refused', 'cancelled')
    ),
    units_total         INTEGER NOT NULL DEFAULT 0 CHECK (units_total >= 0),
    units_done          INTEGER NOT NULL DEFAULT 0 CHECK (units_done >= 0),
    unit_failures       INTEGER NOT NULL DEFAULT 0 CHECK (unit_failures >= 0),
    read_now            INTEGER NOT NULL DEFAULT 0 CHECK (read_now IN (0, 1)),
    storing             INTEGER NOT NULL DEFAULT 0 CHECK (storing IN (0, 1)),
    stored_source_id    INTEGER REFERENCES document_sources(id) ON DELETE SET NULL,
    refusal_reason      TEXT CHECK (refusal_reason IS NULL OR length(refusal_reason) BETWEEN 1 AND 200),
    replaces_source_id  INTEGER REFERENCES document_sources(id) ON DELETE SET NULL,
    title               TEXT CHECK (title IS NULL OR length(title) BETWEEN 1 AND 120),
    level               TEXT CHECK (level IS NULL OR level IN ('normal', 'sensitive')),
    document_date       TEXT CHECK (
        document_date IS NULL OR (
            length(document_date) = 10
            AND document_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
            AND date(document_date) IS document_date
        )
    ),
    created_at          TEXT NOT NULL CHECK (
        length(created_at) = 32
        AND created_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]+00:00'
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(created_at, 1, 19)) IS substr(created_at, 1, 19)
    ),
    updated_at          TEXT NOT NULL CHECK (
        length(updated_at) = 32
        AND updated_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]+00:00'
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(updated_at, 1, 19)) IS substr(updated_at, 1, 19)
    ),
    CHECK (state <> 'refused' OR refusal_reason IS NOT NULL),
    CHECK (state <> 'approved' OR (title IS NOT NULL AND level IS NOT NULL)),
    CHECK (file_name IS NOT NULL OR state IN ('stored', 'refused', 'cancelled')),
    CHECK (storing = 0 OR state = 'approved'),
    CHECK (stored_source_id IS NULL OR state IN ('approved', 'stored'))
) STRICT;

-- The same file once among the live jobs; a finished job frees it.
CREATE UNIQUE INDEX document_jobs_live_file_idx ON document_jobs (file_sha256)
    WHERE state IN ('queued', 'reading', 'read', 'approved');
-- The next job of a lane: the oldest one reading, else the oldest queued.
CREATE INDEX document_jobs_claim_idx ON document_jobs (state, lane, id);
-- The SET NULL when the source a job replaces is deleted.
CREATE INDEX document_jobs_replaces_idx ON document_jobs (replaces_source_id);
-- The SET NULL when the source a job stored is deleted.
CREATE INDEX document_jobs_stored_source_idx ON document_jobs (stored_source_id);

CREATE TABLE document_job_units (
    job_id          INTEGER NOT NULL REFERENCES document_jobs(id) ON DELETE CASCADE,
    unit_index      INTEGER NOT NULL CHECK (unit_index >= 0),
    text            TEXT NOT NULL,
    ocr_confidence  REAL CHECK (ocr_confidence IS NULL OR (ocr_confidence >= 0 AND ocr_confidence <= 1)),
    PRIMARY KEY (job_id, unit_index)
) STRICT;

ALTER TABLE document_sources ADD COLUMN document_date TEXT CHECK (
    document_date IS NULL OR (
        length(document_date) = 10
        AND document_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        AND date(document_date) IS document_date
    )
);
