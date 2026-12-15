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
    async with _built_at(27, tmp_path / "docs.db", monkeypatch):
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


async def test_the_schema_is_at_version_27(owner: int) -> None:
    assert await _scalar("PRAGMA user_version") == 27
    assert db.latest_schema_version() == 27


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

        assert await _scalar("PRAGMA user_version") == db.latest_schema_version()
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


# --- migration 026: the loading queue and the document date (Plan 0093 Task 1) ----------------------

_JOB_STATES = ("queued", "reading", "read", "approved", "stored", "refused", "cancelled")
_LIVE_STATES = ("queued", "reading", "read", "approved")
_FINAL_STATES = ("stored", "refused", "cancelled")


async def _columns(table: str) -> dict[str, tuple[object, ...]]:
    cursor = await db.get_conn().execute(
        'SELECT name, type, "notnull", dflt_value FROM pragma_table_info(?)', (table,)
    )
    columns = {row[0]: tuple(row[1:]) for row in await cursor.fetchall()}
    await cursor.close()
    return columns


async def _job(**columns: object) -> int:
    """Insert a job row of canary values; *columns* override or add to them."""
    row: dict[str, object] = {
        "file_sha256": _SHA,
        "file_name": "informe-canario.pdf",
        "format": "pdf",
        "lane": "light",
        "suggested_level": "normal",
        "state": "queued",
        "created_at": _NOW,
        "updated_at": _NOW,
    } | columns
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    cursor = await db.get_conn().execute(
        f"INSERT INTO document_jobs ({names}) VALUES ({marks})",  # noqa: S608
        tuple(row.values()),
    )
    job_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return job_id


async def _unit(job: int, index: int, **columns: object) -> None:
    row: dict[str, object] = {"job_id": job, "unit_index": index, "text": "texto canario"} | columns
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    await db.get_conn().execute(
        f"INSERT INTO document_job_units ({names}) VALUES ({marks})",  # noqa: S608
        tuple(row.values()),
    )


async def test_migration_026_creates_the_job_and_unit_tables(owner: int) -> None:
    jobs = await _columns("document_jobs")
    units = await _columns("document_job_units")

    assert set(jobs) == {
        "id",
        "file_sha256",
        "file_name",
        "format",
        "lane",
        "suggested_level",
        "state",
        "units_total",
        "units_done",
        "unit_failures",
        "read_now",
        "storing",
        "stored_source_id",
        "refusal_reason",
        "replaces_source_id",
        "title",
        "level",
        "document_date",
        "created_at",
        "updated_at",
        "pipeline_version",
    }
    assert set(units) == {"job_id", "unit_index", "text", "ocr_confidence"}
    assert jobs["state"] == ("TEXT", 1, "'queued'")
    assert jobs["units_total"] == ("INTEGER", 1, "0")
    assert jobs["read_now"] == ("INTEGER", 1, "0")
    assert jobs["storing"] == ("INTEGER", 1, "0")
    assert jobs["title"] == ("TEXT", 0, None)
    assert (await _columns("document_sources"))["document_date"] == ("TEXT", 0, None)


async def test_a_new_job_starts_queued_with_zero_units(owner: int) -> None:
    job = await _job()
    cursor = await db.get_conn().execute(
        "SELECT state, units_total, units_done, unit_failures, refusal_reason, replaces_source_id, "
        "title, level, document_date FROM document_jobs WHERE id = ?",
        (job,),
    )
    assert tuple(await cursor.fetchone() or ()) == ("queued", 0, 0, 0, None, None, None, None, None)
    await cursor.close()


@pytest.mark.parametrize(
    "columns",
    [
        {"file_sha256": "short"},
        {"file_name": ""},
        {"file_name": "x" * 256},
        {"format": "exe"},
        {"format": "camera"},
        {"lane": "medium"},
        {"suggested_level": "security"},
        {"state": "done"},
        {"units_total": -1},
        {"units_done": -1},
        {"unit_failures": -1},
        {"read_now": 2},
        {"read_now": -1},
        {"storing": 2},
        {"storing": 1},  # only an approved job can be claimed by the store
        {"state": "stored", "file_name": None, "storing": 1},
        {"refusal_reason": ""},
        {"refusal_reason": "x" * 201},
        {"state": "refused"},
        {"state": "approved"},
        {"state": "approved", "title": "Informe canario"},
        {"file_name": None},
        {"state": "reading", "file_name": None},
        {"state": "approved", "file_name": None, "title": "Informe canario", "level": "normal"},
        {"state": "approved", "level": "normal"},
        {"title": ""},
        {"title": "x" * 121},
        {"level": "security"},
        {"document_date": "2026-13-01"},
        {"document_date": "2026-02-30"},
        {"document_date": "26-02-03"},
        {"document_date": "2026-2-3"},
        {"document_date": ""},
        {"created_at": "2026-12-08"},
        {"updated_at": "2026-12-08"},
    ],
)
async def test_a_job_outside_its_checks_is_refused(owner: int, columns: dict[str, object]) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await _job(**columns)


@pytest.mark.parametrize("state", _JOB_STATES)
async def test_a_job_accepts_each_state(owner: int, state: str) -> None:
    extra: dict[str, object] = {}
    if state == "refused":
        extra["refusal_reason"] = "No pude leer ese archivo."
    if state == "approved":
        extra |= {"title": "Informe canario", "level": "normal"}
    job = await _job(state=state, **extra)
    assert await _scalar("SELECT state FROM document_jobs WHERE id = ?", job) == state


@pytest.mark.parametrize(
    "stored", ["md", "txt", "pdf", "docx", "xlsx", "csv", "image", "audio", "video"]
)
async def test_a_job_accepts_each_loadable_format(owner: int, stored: str) -> None:
    job = await _job(format=stored)
    assert await _scalar("SELECT format FROM document_jobs WHERE id = ?", job) == stored


async def test_an_approved_job_keeps_its_title_level_and_date(owner: int) -> None:
    job = await _job(
        state="approved", title="Informe canario", level="sensitive", document_date="2026-03-14"
    )
    cursor = await db.get_conn().execute(
        "SELECT title, level, document_date FROM document_jobs WHERE id = ?", (job,)
    )
    assert tuple(await cursor.fetchone() or ()) == ("Informe canario", "sensitive", "2026-03-14")
    await cursor.close()


@pytest.mark.parametrize("live", _LIVE_STATES)
async def test_the_same_file_twice_among_live_jobs_is_refused_by_the_index(
    owner: int, live: str
) -> None:
    extra: dict[str, object] = {}
    if live == "approved":
        extra = {"title": "Informe canario", "level": "normal"}
    await _job(state=live, **extra)
    with pytest.raises(sqlite3.IntegrityError, match="file_sha256"):
        await _job()


@pytest.mark.parametrize("final", _FINAL_STATES)
async def test_a_final_job_does_not_hold_its_file(owner: int, final: str) -> None:
    extra: dict[str, object] = {}
    if final == "refused":
        extra["refusal_reason"] = "No pude leer ese archivo."
    await _job(state=final, **extra)
    await _job(state=final, **extra)  # several final jobs of one file may coexist
    live = await _job()
    assert live > 0
    with pytest.raises(sqlite3.IntegrityError):
        await _job()


async def test_ending_a_live_job_frees_its_file(owner: int) -> None:
    job = await _job()
    await db.get_conn().execute("UPDATE document_jobs SET state = 'cancelled' WHERE id = ?", (job,))
    assert await _job() != job


async def test_the_live_file_index_is_partial_and_unique(owner: int) -> None:
    cursor = await db.get_conn().execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'document_jobs' "
        "AND sql IS NOT NULL"
    )
    statements = [str(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    unique = [sql for sql in statements if "UNIQUE" in sql.upper()]
    assert len(unique) == 1
    assert "file_sha256" in unique[0]
    for state in _LIVE_STATES:
        assert f"'{state}'" in unique[0]
    for state in _FINAL_STATES:
        assert f"'{state}'" not in unique[0]


async def test_units_are_unique_per_job_and_index(owner: int) -> None:
    job = await _job()
    other = await _job(file_sha256="b" * 64)
    await _unit(job, 0)
    await _unit(job, 1)
    await _unit(other, 0)
    with pytest.raises(sqlite3.IntegrityError):
        await _unit(job, 0)


@pytest.mark.parametrize(
    "index, columns",
    [
        (-1, {}),
        (0, {"ocr_confidence": -0.01}),
        (0, {"ocr_confidence": 1.01}),
        (0, {"text": None}),
    ],
)
async def test_a_unit_outside_its_checks_is_refused(
    owner: int, index: int, columns: dict[str, object]
) -> None:
    job = await _job()
    with pytest.raises(sqlite3.IntegrityError):
        await _unit(job, index, **columns)


async def test_a_unit_may_have_a_confidence_or_none(owner: int) -> None:
    job = await _job()
    await _unit(job, 0, ocr_confidence=0.5)
    await _unit(job, 1)
    assert (
        await _scalar("SELECT ocr_confidence FROM document_job_units WHERE unit_index = 0") == 0.5
    )
    assert (
        await _scalar("SELECT ocr_confidence FROM document_job_units WHERE unit_index = 1") is None
    )


async def test_a_unit_needs_a_job(owner: int) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await _unit(9999, 0)


async def test_deleting_a_job_deletes_its_units(owner: int) -> None:
    job = await _job()
    other = await _job(file_sha256="b" * 64)
    await _unit(job, 0)
    await _unit(job, 1)
    await _unit(other, 0)

    await db.get_conn().execute("DELETE FROM document_jobs WHERE id = ?", (job,))

    assert await _scalar("SELECT COUNT(*) FROM document_job_units WHERE job_id = ?", job) == 0
    assert await _scalar("SELECT COUNT(*) FROM document_job_units WHERE job_id = ?", other) == 1


async def test_deleting_the_source_a_job_replaces_keeps_the_job(owner: int) -> None:
    source = await _source(owner)
    job = await _job(replaces_source_id=source)
    assert await _scalar("SELECT replaces_source_id FROM document_jobs WHERE id = ?", job) == source

    await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (source,))

    assert await _scalar("SELECT COUNT(*) FROM document_jobs WHERE id = ?", job) == 1
    assert (
        await _scalar("SELECT replaces_source_id IS NULL FROM document_jobs WHERE id = ?", job) == 1
    )


async def test_a_job_cannot_replace_a_source_that_does_not_exist(owner: int) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await _job(replaces_source_id=9999)


async def test_a_source_keeps_a_valid_date_or_none(owner: int) -> None:
    dated = await _source(owner, sha="1" * 64)
    undated = await _source(owner, sha="2" * 64)
    await db.get_conn().execute(
        "UPDATE document_sources SET document_date = '2026-03-14' WHERE id = ?", (dated,)
    )
    assert (
        await _scalar("SELECT document_date FROM document_sources WHERE id = ?", dated)
        == "2026-03-14"
    )
    assert await _scalar("SELECT document_date FROM document_sources WHERE id = ?", undated) is None


@pytest.mark.parametrize(
    "value", ["2026-13-01", "2026-02-30", "26-03-14", "2026-3-14", "2026/03/14", "", "2026-03-14 "]
)
async def test_a_source_refuses_a_date_that_is_not_an_iso_day(owner: int, value: str) -> None:
    source = await _source(owner)
    with pytest.raises(sqlite3.IntegrityError):
        await db.get_conn().execute(
            "UPDATE document_sources SET document_date = ? WHERE id = ?", (value, source)
        )


async def test_migration_026_keeps_every_source_section_and_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _built_at(25, tmp_path / "v25.db", monkeypatch) as every_migration:
        owner = await upsert_entity(name="Canary Owner", type="person")
        kept = await _source(owner, values={"format": "pdf"})
        section = await _section(kept, 0, "zzcanaryzz filtro")
        await _traced(kept, 1, page_from=2, page_to=3, ocr_confidence=0.5, language="es")
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _scalar("PRAGMA user_version") == db.latest_schema_version()
        assert await _scalar("PRAGMA foreign_key_check") is None
        assert (
            await _scalar("SELECT document_date FROM document_sources WHERE id = ?", kept) is None
        )
        assert (
            await _scalar("SELECT pipeline_version FROM document_sources WHERE id = ?", kept)
            == "legacy"
        )
        assert (
            await _scalar("SELECT COUNT(*) FROM document_sections WHERE source_id = ?", kept) == 2
        )
        assert (
            await _scalar("SELECT body FROM document_sections WHERE id = ?", section)
            == "zzcanaryzz filtro"
        )
        assert await _fts_count("zzcanaryzz") == 1
        for name in (
            "document_sources_loaded_by_idx",
            "document_sources_scope_locked",
            "document_sections_ai",
            "document_sections_ad",
            "document_sections_text_locked",
        ):
            assert await _scalar("SELECT COUNT(*) FROM sqlite_master WHERE name = ?", name) == 1
        # the new tables work on the migrated file
        job = await _job(replaces_source_id=kept)
        await _unit(job, 0)
        await db.get_conn().execute("DELETE FROM document_sources WHERE id = ?", (kept,))
        assert await _scalar("SELECT COUNT(*) FROM document_sections") == 0
        # Task 9: the trigger ends the job that would replace the deleted source, units erased.
        assert await _scalar("SELECT state FROM document_jobs WHERE id = ?", job) == "cancelled"
        assert await _scalar("SELECT COUNT(*) FROM document_job_units") == 0


@pytest.mark.parametrize("final", _FINAL_STATES)
async def test_an_ended_job_may_hold_no_name_title_or_date(owner: int, final: str) -> None:
    extra: dict[str, object] = {}
    if final == "refused":
        extra["refusal_reason"] = "No pude leer ese archivo."
    job = await _job(state=final, file_name=None, title=None, document_date=None, **extra)
    cursor = await db.get_conn().execute(
        "SELECT file_name, title, document_date FROM document_jobs WHERE id = ?", (job,)
    )
    assert tuple(await cursor.fetchone() or ()) == (None, None, None)
    await cursor.close()


async def test_a_cancelled_job_may_carry_a_reason(owner: int) -> None:
    job = await _job(state="cancelled", refusal_reason="No pude leer ese archivo.")
    assert (
        await _scalar("SELECT refusal_reason FROM document_jobs WHERE id = ?", job)
        == "No pude leer ese archivo."
    )


async def test_a_live_job_cannot_lose_its_name_but_an_ended_one_may(owner: int) -> None:
    job = await _job()
    with pytest.raises(sqlite3.IntegrityError):
        await db.get_conn().execute(
            "UPDATE document_jobs SET file_name = NULL WHERE id = ?", (job,)
        )
    await db.get_conn().execute(
        "UPDATE document_jobs SET state = 'cancelled', file_name = NULL WHERE id = ?", (job,)
    )
    assert await _scalar("SELECT file_name FROM document_jobs WHERE id = ?", job) is None


# --- migration 027: the pipeline version of a queued re-read (Plan 0093 Task 14f) ---------------------


async def test_migration_027_adds_the_pipeline_version_to_a_database_that_ran_026(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database at version 26 (as the real one is: 026 has no such column) gains it at 27."""
    async with _built_at(26, tmp_path / "v26.db", monkeypatch) as every_migration:
        assert await _scalar("PRAGMA user_version") == 26
        assert "pipeline_version" not in await _columns("document_jobs")
        old = await _job()
        await db.get_conn().commit()
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()

        assert await _scalar("PRAGMA user_version") == 27
        assert await _scalar("PRAGMA foreign_key_check") is None
        assert (await _columns("document_jobs"))["pipeline_version"] == ("TEXT", 0, None)
        assert await _scalar("SELECT pipeline_version FROM document_jobs WHERE id = ?", old) is None
        assert await _scalar("SELECT state FROM document_jobs WHERE id = ?", old) == "queued"
        kept = await _job(file_sha256="b" * 64, pipeline_version="canary-pipeline-1")
        assert (
            await _scalar("SELECT pipeline_version FROM document_jobs WHERE id = ?", kept)
            == "canary-pipeline-1"
        )
        for value in ("", "x" * 201):
            with pytest.raises(sqlite3.IntegrityError):
                await _job(file_sha256="c" * 64, pipeline_version=value)


async def test_a_fresh_database_and_a_migrated_one_have_the_same_job_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _built_at(27, tmp_path / "fresh.db", monkeypatch):
        fresh = await _columns("document_jobs")
    async with _built_at(26, tmp_path / "old.db", monkeypatch) as every_migration:
        monkeypatch.setattr(db, "_MIGRATIONS", every_migration)
        await db.run_migrations()
        assert await _columns("document_jobs") == fresh
