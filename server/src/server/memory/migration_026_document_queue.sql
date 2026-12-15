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
-- source a re-read or an approved new version replaces. `pipeline_version` is the version a queued
-- re-read was made for (NULL for any other job): an ended re-read only stops the planner from
-- queueing the same source again for that same version, never for a newer one. Deleting a source ends, in the same
-- transaction, every live job that would store it again (trigger `document_sources_forgotten`
-- below), so a forgotten document never comes back through the queue.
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
    pipeline_version    TEXT CHECK (pipeline_version IS NULL OR length(pipeline_version) BETWEEN 1 AND 200),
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

-- A source is deleted for good (the deletion register, the cascade of its owner, the alta's
-- `--replace`): the same transaction (1) owes the deletion of its kept original (`meta` key
-- `document_originals_owed`, a list of hashes the server unlinks after the commit once no source
-- and no live job holds the bytes) and (2) ends every live job that would store the document
-- again: the job that stored it, and a job that replaces it or holds its file and has stored
-- nothing and is not claimed. A claimed job that has stored nothing is the one doing the
-- replacement, so its own deletion never ends it; a job that already stored another source is
-- left alone. Ending a job erases its text, name, title and date as `finish` does (the keys would
-- only null the links afterwards, and a CHECK refuses a stored source on an ended job).
--
-- Why a trigger and not Python: a source is deleted by a cascade (its owner's deletion) and by
-- `delete_sources_by_channel` as well as by the register, and a trigger is the only construct a
-- future delete path cannot forget; it also runs in the same transaction, so there is no moment
-- when the source is gone and its original or its job is not yet accounted for. The Python twin of
-- the rules written here is `document_jobs` (`LIVE_STATES`, `finish`) and `document_originals_owed`
-- (the list); `tests/integration/test_deletion_register.py` pins that the trigger ends a job exactly as
-- `finish` does and with the same live states, so a change to one must change the other (and, once
-- this migration is released, a new migration that drops and recreates the trigger).
-- Instants: a trigger takes no arguments, so it cannot receive the caller's `now` as ADR 0038
-- decision 5 wants; it writes the wall clock in the very same form (UTC, microseconds, `+00:00`),
-- and a test pins the format. The job's `updated_at` is therefore the wall clock, not the caller's.
-- The match on the same file hash is not scoped to an owner: a job has no owner column and the
-- `personal` profile has one owner. With the `family` profile (several owners) a job should
-- carry its owner, and this clause be scoped to it.
CREATE TRIGGER document_sources_forgotten BEFORE DELETE ON document_sources BEGIN
    INSERT INTO meta (key, value, updated_at)
    VALUES (
        'document_originals_owed', old.file_sha256,
        strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000+00:00'
    )
    ON CONFLICT (key) DO UPDATE SET
        value = meta.value || ',' || excluded.value, updated_at = excluded.updated_at;
    DELETE FROM document_job_units WHERE job_id IN (
        SELECT id FROM document_jobs
        WHERE state IN ('queued', 'reading', 'read', 'approved')
          AND (
              stored_source_id = old.id
              OR (
                  stored_source_id IS NULL AND storing = 0
                  AND (replaces_source_id = old.id OR file_sha256 = old.file_sha256)
              )
          )
    );
    UPDATE document_jobs SET
        state = 'cancelled', refusal_reason = NULL, file_name = NULL, title = NULL,
        document_date = NULL, storing = 0, stored_source_id = NULL,
        updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000+00:00'
    WHERE state IN ('queued', 'reading', 'read', 'approved')
      AND (
          stored_source_id = old.id
          OR (
              stored_source_id IS NULL AND storing = 0
              AND (replaces_source_id = old.id OR file_sha256 = old.file_sha256)
          )
      );
END;
