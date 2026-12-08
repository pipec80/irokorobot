"""Migration 023: the documents' tables, their indexes and the audit kinds (Plan 0088 Task B1, D-8).

Canary rows only.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import sqlite3
import struct
from typing import TYPE_CHECKING

import pytest
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    record_admin_operation,
)
from server.memory.declarative import upsert_entity
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = "2026-11-23T10:00:00.000000+00:00"
_SHA = "a" * 64
_DIM = 768


@asynccontextmanager
async def _built_at(
    version: int, path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[db.Migration, ...]]:
    """A database built by the real migrations up to *version*; yields the full list."""
    monkeypatch.setattr(settings, "brain_db_path", path)
    db._conn = None
    try:
        await db.open_db()
        every_migration = db._MIGRATIONS
        monkeypatch.setattr(db, "_MIGRATIONS", tuple(m for m in every_migration if m[0] <= version))
        await db.run_migrations()
        yield every_migration
    finally:
        await db.close_db()
        db._conn = None


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    async with _built_at(25, tmp_path / "docs.db", monkeypatch):
        yield await upsert_entity(name="Canary Owner", type="person")


async def _scalar(sql: str, *params: object) -> object:
    cursor = await db.get_conn().execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None else row[0]


async def _source(
    owner: int,
    *,
    sha: str = _SHA,
    loader: int | None = None,
    values: dict[str, object] | None = None,
) -> int:
    row = {
        "title": "Manual canario",
        "format": "md",
        "level": "normal",
        "channel": "admin_local",
        "loaded_at": _NOW,
        "sections": 1,
        "characters": 10,
    } | (values or {})
    cursor = await db.get_conn().execute(
        "INSERT INTO document_sources (owner_entity_id, title, file_sha256, format, level, "
        "channel, loaded_at, loaded_by_entity_id, sections, characters) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            owner,
            row["title"],
            sha,
            row["format"],
            row["level"],
            row["channel"],
            row["loaded_at"],
            loader,
            row["sections"],
            row["characters"],
        ),
    )
    source_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return source_id


async def _section(source: int, position: int, body: str, *, legacy: bool = False) -> int:
    """Insert a section the way the store does: the word index reads ``lexical_body`` (025)."""
    if legacy:  # a database before migration 025 has no such column
        cursor = await db.get_conn().execute(
            "INSERT INTO document_sections (source_id, position, heading, body, body_sha256) "
            "VALUES (?, ?, '', ?, ?)",
            (source, position, body, _SHA),
        )
    else:
        cursor = await db.get_conn().execute(
            "INSERT INTO document_sections (source_id, position, heading, body, body_sha256, "
            "lexical_body) VALUES (?, ?, '', ?, ?, ?)",
            (source, position, body, _SHA, body),
        )
    section_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return section_id


async def _traced(source: int, position: int, **columns: object) -> int:
    """Insert a section with the given traceability columns set."""
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    cursor = await db.get_conn().execute(
        "INSERT INTO document_sections (source_id, position, heading, body, body_sha256, "  # noqa: S608
        f"lexical_body, {names}) VALUES (?, ?, '', 'zzcuerpo', ?, 'zzcuerpo', {marks})",
        (source, position, _SHA, *columns.values()),
    )
    section_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return section_id


async def _vector(section: int, owner: int, level: str, source: int) -> None:
    await db.get_conn().execute(
        "INSERT INTO document_sections_vec (rowid, owner_entity_id, level, source_id, embedding) "
        "VALUES (?, ?, ?, ?, ?)",
        (section, owner, level, source, struct.pack(f"{_DIM}f", *([1.0] + [0.0] * (_DIM - 1)))),
    )


async def test_the_schema_is_at_version_25(owner: int) -> None:
    assert await _scalar("PRAGMA user_version") == 25
    assert db.latest_schema_version() == 25


@pytest.mark.parametrize("stored", ["docx", "xlsx", "csv", "image", "audio", "video"])
async def test_migration_024_accepts_each_new_format(owner: int, stored: str) -> None:
    source = await _source(owner, values={"format": stored})
    assert await _scalar("SELECT format FROM document_sources WHERE id = ?", source) == stored


async def test_migration_024_keeps_every_row_index_trigger_and_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _built_at(23, tmp_path / "v23.db", monkeypatch) as every_migration:
        owner = await upsert_entity(name="Canary Owner", type="person")
        loader = await upsert_entity(name="Canary Builder", type="person")
        kept = await _source(owner, loader=loader, values={"format": "pdf"})
        await _section(kept, 0, "zzcanaryzz filtro", legacy=True)
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _scalar("PRAGMA user_version") == db.latest_schema_version()
        assert await _scalar("SELECT format FROM document_sources WHERE id = ?", kept) == "pdf"
        assert await _scalar("PRAGMA foreign_key_check") is None
        for name in ("document_sources_loaded_by_idx", "document_sources_scope_locked"):
            assert await _scalar("SELECT COUNT(*) FROM sqlite_master WHERE name = ?", name) == 1
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            await db.get_conn().execute(
                "UPDATE document_sources SET level = 'sensitive' WHERE id = ?", (kept,)
            )
        assert (
            await _scalar("SELECT seq FROM sqlite_sequence WHERE name = 'document_sources'") == kept
        )
        await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (kept,))
        assert await _scalar("SELECT COUNT(*) FROM document_sections") == 0


async def test_migration_024_never_reuses_the_id_of_a_removed_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final review M2: an audit row names a source by id; a removed top id stays retired."""
    async with _built_at(23, tmp_path / "v23.db", monkeypatch) as every_migration:
        owner = await upsert_entity(name="Canary Owner", type="person")
        await _source(owner, sha="1" * 64)
        removed = await _source(owner, sha="2" * 64)
        await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (removed,))
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _source(owner, sha="3" * 64) == removed + 1


@pytest.mark.parametrize(
    "column, value",
    [
        ("title", ""),
        ("title", "x" * 121),
        ("format", "exe"),
        ("level", "security"),
        ("channel", "voice"),
        ("loaded_at", "2026-11-23"),
        ("sections", -1),
    ],
)
async def test_a_source_outside_its_checks_is_refused(
    owner: int, column: str, value: object
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await _source(owner, values={column: value})


async def test_the_same_file_twice_for_one_owner_is_refused(owner: int) -> None:
    other = await upsert_entity(name="Canary Other", type="person")
    await _source(owner)
    await _source(other)
    with pytest.raises(sqlite3.IntegrityError):
        await _source(owner)


async def test_a_section_body_is_bounded_and_immutable(owner: int) -> None:
    source = await _source(owner)
    with pytest.raises(sqlite3.IntegrityError):
        await _section(source, 0, "")
    with pytest.raises(sqlite3.IntegrityError):
        await _section(source, 0, "x" * 1201)
    section = await _section(source, 0, "zzcanaryzz filtro")
    with pytest.raises(sqlite3.IntegrityError):
        await _section(source, 0, "another body at the same position")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        await db.get_conn().execute(
            "UPDATE document_sections SET body = 'changed' WHERE id = ?", (section,)
        )


async def test_deleting_a_source_removes_its_sections_words_and_vectors(owner: int) -> None:
    source = await _source(owner)
    section = await _section(source, 0, "zzcanaryzz filtro")
    await _vector(section, owner, "normal", source)
    assert (
        await _scalar(
            "SELECT COUNT(*) FROM document_sections_fts WHERE document_sections_fts MATCH 'zzcanaryzz'"
        )
        == 1
    )

    await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (source,))

    assert await _scalar("SELECT COUNT(*) FROM document_sections") == 0
    assert await _scalar("SELECT COUNT(*) FROM document_sections_fts_docsize") == 0
    assert await _scalar("SELECT COUNT(*) FROM document_sections_vec") == 0


async def test_deleting_the_loader_keeps_the_source(owner: int) -> None:
    loader = await upsert_entity(name="Canary Builder", type="person")
    source = await _source(owner, loader=loader)
    await db.get_conn().execute("DELETE FROM entities WHERE id = ?", (loader,))
    assert (
        await _scalar(
            "SELECT loaded_by_entity_id IS NULL FROM document_sources WHERE id = ?", source
        )
        == 1
    )


async def test_the_level_and_source_filters_hold_inside_the_knn(owner: int) -> None:
    first = await _source(owner, sha="1" * 64)
    second = await _source(owner, sha="2" * 64, values={"level": "sensitive"})
    near_first = await _section(first, 0, "uno")
    near_second = await _section(second, 0, "dos")
    await _vector(near_first, owner, "normal", first)
    await _vector(near_second, owner, "sensitive", second)
    query = struct.pack(f"{_DIM}f", *([1.0] + [0.0] * (_DIM - 1)))

    cursor = await db.get_conn().execute(
        "SELECT rowid FROM document_sections_vec WHERE embedding MATCH ? AND k = 5 "
        "AND owner_entity_id = ? AND level IN ('normal') AND source_id IN (?, ?)",
        (query, owner, first, second),
    )
    rows = [int(row[0]) for row in await cursor.fetchall()]
    await cursor.close()

    assert rows == [near_first]


async def test_migration_023_keeps_the_audit_and_accepts_a_document_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _built_at(22, tmp_path / "v22.db", monkeypatch) as every_migration:
        await db.get_conn().execute(
            "INSERT INTO admin_audit (recorded_at, actor_label, actor_role, channel, operation, "
            "target_kind, field_id, target_entity_id, outcome, reason) "
            "VALUES (?, 'Canary Admin', 'owner', 'admin_local', 'export', 'household_data', "
            "'all', NULL, 'applied', NULL)",
            (_NOW,),
        )
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _scalar("SELECT COUNT(*) FROM admin_audit") == 1
        entry = await record_admin_operation(
            actor_label="Canary Admin",
            actor_role=AdminActorRole.OWNER,
            operation=AdminOperationKind.LIST,
            target_kind=TargetKind.DOCUMENT,
            field_id=None,
            target_entity_id=None,
            outcome=AdminOutcomeStatus.APPLIED,
            reason=None,
            recorded_at=_NOW,
        )
        assert entry.target_kind is TargetKind.DOCUMENT
        assert await _scalar("PRAGMA foreign_key_check") is None


async def _fts_count(match: str) -> int:
    cursor = await db.get_conn().execute(
        "SELECT COUNT(*) FROM document_sections_fts WHERE document_sections_fts MATCH ?", (match,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    return 0 if row is None else int(row[0])


async def test_migration_025_adds_the_traceability_columns(owner: int) -> None:
    cursor = await db.get_conn().execute(
        "SELECT name, type, \"notnull\", dflt_value FROM pragma_table_info('document_sections')"
    )
    sections = {row[0]: tuple(row[1:]) for row in await cursor.fetchall()}
    await cursor.close()
    cursor = await db.get_conn().execute(
        "SELECT name, type, \"notnull\", dflt_value FROM pragma_table_info('document_sources')"
    )
    sources = {row[0]: tuple(row[1:]) for row in await cursor.fetchall()}
    await cursor.close()

    assert sections["page_from"] == ("INTEGER", 0, None)
    assert sections["page_to"] == ("INTEGER", 0, None)
    assert sections["ocr_confidence"] == ("REAL", 0, None)
    assert sections["language"] == ("TEXT", 0, None)
    assert sections["lexical_body"] == ("TEXT", 0, None)
    assert sources["pipeline_version"] == ("TEXT", 1, "'legacy'")


async def test_a_source_without_a_pipeline_version_is_legacy(owner: int) -> None:
    source = await _source(owner)
    assert (
        await _scalar("SELECT pipeline_version FROM document_sources WHERE id = ?", source)
        == "legacy"
    )


async def test_a_traced_section_keeps_its_pages_confidence_and_language(owner: int) -> None:
    source = await _source(owner)
    section = await _traced(source, 0, page_from=2, page_to=4, ocr_confidence=0.5, language="pt")
    cursor = await db.get_conn().execute(
        "SELECT page_from, page_to, ocr_confidence, language FROM document_sections WHERE id = ?",
        (section,),
    )
    assert tuple(await cursor.fetchone() or ()) == (2, 4, 0.5, "pt")
    await cursor.close()
    unread = await _section(source, 1, "otro")
    cursor = await db.get_conn().execute(
        "SELECT page_from, page_to, ocr_confidence, language FROM document_sections WHERE id = ?",
        (unread,),
    )
    assert tuple(await cursor.fetchone() or ()) == (None, None, None, None)
    await cursor.close()


@pytest.mark.parametrize(
    "columns",
    [
        {"page_from": 0, "page_to": 1},
        {"page_from": 1, "page_to": 0},
        {"page_from": 3},
        {"page_to": 3},
        {"page_from": 5, "page_to": 4},
        {"ocr_confidence": -0.01},
        {"ocr_confidence": 1.01},
        {"language": "fr"},
        {"language": ""},
    ],
)
async def test_a_section_outside_its_traceability_checks_is_refused(
    owner: int, columns: dict[str, object]
) -> None:
    source = await _source(owner)
    with pytest.raises(sqlite3.IntegrityError):
        await _traced(source, 0, **columns)


async def test_the_pages_of_a_stored_section_cannot_be_made_inconsistent(owner: int) -> None:
    source = await _source(owner)
    section = await _traced(source, 0, page_from=3, page_to=4)
    for change in ("page_to = 2", "page_from = NULL", "page_from = 5"):
        with pytest.raises(sqlite3.IntegrityError):
            await db.get_conn().execute(
                f"UPDATE document_sections SET {change} WHERE id = ?",  # noqa: S608
                (section,),
            )


async def test_the_derived_lexical_body_is_immutable_like_the_text(owner: int) -> None:
    source = await _source(owner)
    section = await _section(source, 0, "zzcanaryzz filtro")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        await db.get_conn().execute(
            "UPDATE document_sections SET lexical_body = 'changed' WHERE id = ?", (section,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        await db.get_conn().execute(
            "UPDATE document_sections SET heading = 'changed' WHERE id = ?", (section,)
        )


async def test_the_word_index_reads_the_heading_and_the_lexical_body(owner: int) -> None:
    source = await _source(owner)
    await db.get_conn().execute(
        "INSERT INTO document_sections (source_id, position, heading, body, body_sha256, "
        "lexical_body) VALUES (?, 0, 'zzencabezado', 'zzcuerpo original', ?, 'zzlexico plegado')",
        (source, _SHA),
    )

    assert await _fts_count("zzlexico") == 1
    assert await _fts_count("zzencabezado") == 1
    assert await _fts_count("zzcuerpo") == 0


async def test_migration_025_keeps_the_rows_and_their_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _built_at(24, tmp_path / "v24.db", monkeypatch) as every_migration:
        owner = await upsert_entity(name="Canary Owner", type="person")
        kept = await _source(owner, values={"format": "pdf"})
        section = await _section(kept, 0, "zzcanaryzz filtro", legacy=True)
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _scalar("PRAGMA user_version") == 25
        assert await _scalar("PRAGMA foreign_key_check") is None
        cursor = await db.get_conn().execute(
            "SELECT page_from, page_to, ocr_confidence, language, lexical_body, body "
            "FROM document_sections WHERE id = ?",
            (section,),
        )
        row = tuple(await cursor.fetchone() or ())
        await cursor.close()
        assert row == (None, None, None, None, "zzcanaryzz filtro", "zzcanaryzz filtro")
        assert (
            await _scalar("SELECT pipeline_version FROM document_sources WHERE id = ?", kept)
            == "legacy"
        )
        assert await _fts_count("zzcanaryzz") == 1
        for name in (
            "document_sections_ai",
            "document_sections_ad",
            "document_sections_text_locked",
        ):
            assert await _scalar("SELECT COUNT(*) FROM sqlite_master WHERE name = ?", name) == 1
        await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (kept,))
        assert await _scalar("SELECT COUNT(*) FROM document_sections_fts_docsize") == 0
        assert await _fts_count("zzcanaryzz") == 0


async def test_a_source_s_level_and_owner_never_change(owner: int) -> None:
    """Review: the KNN's metadata would keep the old level; a new level is a new source."""
    source = await _source(owner)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        await db.get_conn().execute(
            "UPDATE document_sources SET level = 'sensitive' WHERE id = ?", (source,)
        )
