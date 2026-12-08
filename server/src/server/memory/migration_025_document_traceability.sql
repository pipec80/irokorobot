-- Migration 25 — every document section is traceable (Plan 0092 Task 6, ADR 0043 decision 2).
-- `ADD COLUMN` only, the cheapest form (ADR 0038): a section gains the pages it came from
-- (`page_from`, `page_to`, both NULL or both set), the lowest OCR line confidence of its text, its
-- language, and `lexical_body`, the derived text the word index reads (what is folded for search;
-- `body` stays the original text, immutable). A source gains the `pipeline_version` that read it,
-- `legacy` for every row stored before this migration. Every per-column CHECK rides on its
-- `ADD COLUMN` (SQLite tests it against the existing rows); the one rule that spans two columns,
-- the pages as a pair in order, is a pair of triggers, since `ADD COLUMN` cannot carry a
-- table-level CHECK. The word index is rebuilt to read `heading` and `lexical_body`: its triggers
-- and the text lock follow, and every existing row gets `lexical_body = body` first, so a search
-- finds what it found before. The old index is dropped (a rebuild migration: the runner compacts
-- the file afterwards, so no page of the old index outlives it). No transaction statements: the
-- runner wraps this file.

DROP TRIGGER document_sections_ai;
DROP TRIGGER document_sections_ad;
DROP TRIGGER document_sections_text_locked;
DROP TABLE document_sections_fts;

ALTER TABLE document_sections ADD COLUMN page_from INTEGER
    CHECK (page_from IS NULL OR page_from >= 1);
ALTER TABLE document_sections ADD COLUMN page_to INTEGER
    CHECK (page_to IS NULL OR page_to >= 1);
ALTER TABLE document_sections ADD COLUMN ocr_confidence REAL
    CHECK (ocr_confidence IS NULL OR (ocr_confidence >= 0 AND ocr_confidence <= 1));
ALTER TABLE document_sections ADD COLUMN language TEXT
    CHECK (language IS NULL OR language IN ('es', 'en', 'pt'));
ALTER TABLE document_sections ADD COLUMN lexical_body TEXT;
ALTER TABLE document_sources ADD COLUMN pipeline_version TEXT NOT NULL DEFAULT 'legacy'
    CHECK (length(pipeline_version) BETWEEN 1 AND 200);

UPDATE document_sections SET lexical_body = body;

CREATE VIRTUAL TABLE document_sections_fts USING fts5(
    heading, lexical_body, content='document_sections', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
INSERT INTO document_sections_fts (document_sections_fts, rank) VALUES ('secure-delete', 1);

CREATE TRIGGER document_sections_ai AFTER INSERT ON document_sections BEGIN
    INSERT INTO document_sections_fts (rowid, heading, lexical_body)
    VALUES (new.id, new.heading, new.lexical_body);
END;

CREATE TRIGGER document_sections_ad AFTER DELETE ON document_sections BEGIN
    INSERT INTO document_sections_fts (document_sections_fts, rowid, heading, lexical_body)
    VALUES ('delete', old.id, old.heading, old.lexical_body);
    DELETE FROM document_sections_vec WHERE rowid = old.id;
END;

-- A derived column is set once, at insert, like the text it derives from: changing it would
-- desynchronise the word index (the same lock as `body` and `heading`).
CREATE TRIGGER document_sections_text_locked
BEFORE UPDATE OF body, heading, lexical_body ON document_sections BEGIN
    SELECT RAISE(ABORT, 'document section text is immutable');
END;

-- The pages are a pair in order: both NULL (Markdown, text, camera) or both set with
-- `page_to >= page_from`.
CREATE TRIGGER document_sections_pages_checked_on_insert
BEFORE INSERT ON document_sections
WHEN (new.page_from IS NULL) <> (new.page_to IS NULL) OR new.page_to < new.page_from BEGIN
    SELECT RAISE(ABORT, 'document section pages must be a pair in order');
END;

CREATE TRIGGER document_sections_pages_checked_on_update
BEFORE UPDATE OF page_from, page_to ON document_sections
WHEN (new.page_from IS NULL) <> (new.page_to IS NULL) OR new.page_to < new.page_from BEGIN
    SELECT RAISE(ABORT, 'document section pages must be a pair in order');
END;

INSERT INTO document_sections_fts (document_sections_fts) VALUES ('rebuild');
