-- Migration 24 — the stored formats of R2b (Plan 0091 Task 2, ADR 0042 decision 2).
-- `document_sources.format` has a closed CHECK, so the table is rebuilt as migration 022 rebuilt
-- `admin_audit`, adding `docx`, `xlsx`, `csv`, `image`, `audio` and `video`. Every row and id is
-- kept, and so is the AUTOINCREMENT counter itself, carried across as migration 020 did: an audit
-- row names a source by id, so the id of a removed source is never given again (copying the rows
-- alone would bring the counter down to the highest id left). Its index and its trigger are created
-- again, and `document_sections` keeps its foreign key by the table's name, so a section still
-- cascades with its source. The runner turns foreign keys off for the rebuild and proves nothing
-- dangles. No transaction statements: the runner wraps this file.

CREATE TABLE document_sources_new (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_entity_id       INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    title                 TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
    file_sha256           TEXT NOT NULL CHECK (length(file_sha256) = 64),
    format                TEXT NOT NULL CHECK (
        format IN ('md', 'txt', 'pdf', 'camera', 'docx', 'xlsx', 'csv', 'image', 'audio', 'video')
    ),
    level                 TEXT NOT NULL CHECK (level IN ('normal', 'sensitive')),
    channel               TEXT NOT NULL
                          CHECK (channel IN ('admin_local', 'import_file', 'voice_camera')),
    loaded_at             TEXT NOT NULL CHECK (
        length(loaded_at) = 32
        AND loaded_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]+00:00'
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(loaded_at, 1, 19)) IS substr(loaded_at, 1, 19)
    ),
    loaded_by_entity_id   INTEGER REFERENCES entities(id) ON DELETE SET NULL,
    sections              INTEGER NOT NULL CHECK (sections >= 0),
    characters            INTEGER NOT NULL CHECK (characters >= 0),
    UNIQUE (owner_entity_id, file_sha256)
) STRICT;

INSERT INTO document_sources_new (
    id, owner_entity_id, title, file_sha256, format, level, channel, loaded_at,
    loaded_by_entity_id, sections, characters
)
SELECT
    id, owner_entity_id, title, file_sha256, format, level, channel, loaded_at,
    loaded_by_entity_id, sections, characters
FROM document_sources;

CREATE TEMP TABLE _document_sources_counter AS
SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name = 'document_sources'), 0) AS seq;

DROP TABLE document_sources;
ALTER TABLE document_sources_new RENAME TO document_sources;

DELETE FROM sqlite_sequence WHERE name = 'document_sources';
INSERT INTO sqlite_sequence (name, seq)
SELECT 'document_sources', max(
    (SELECT seq FROM _document_sources_counter),
    coalesce((SELECT max(id) FROM document_sources), 0)
);
DROP TABLE _document_sources_counter;

CREATE INDEX document_sources_loaded_by_idx ON document_sources (loaded_by_entity_id);

-- The KNN filters by the level and the owner the vectors carry: a source never changes either
-- (a new level is a new source), so the metadata can never go stale.
CREATE TRIGGER document_sources_scope_locked
BEFORE UPDATE OF level, owner_entity_id ON document_sources BEGIN
    SELECT RAISE(ABORT, 'document source level and owner are immutable');
END;
