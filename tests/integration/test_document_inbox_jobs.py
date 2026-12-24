"""The database half of the document inbox (Plan 0093 Task 2, N-11): the job row of a staged file.

Canary values only. The database is a real temporary one; no file is touched here.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from server.memory import document_inbox_jobs as inbox_jobs, document_jobs, document_store
from server.memory.declarative import upsert_entity
from server.memory.document_gate import ACTIVE
from server.memory.document_jobs import DUPLICATE, JobState, Lane
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from server.memory.document_gate import DocumentFileFormat

pytestmark = pytest.mark.integration

_TEXT = b"epicrisis canaria, texto de la pagina uno"
_SHA = hashlib.sha256(_TEXT).hexdigest()
_NAME = "informe-canario.txt"


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """A temporary database with one owner entity."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "jobs.db")
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    try:
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


async def _record(
    owner: int,
    *,
    refusal: str | None = None,
    stored_format: DocumentFileFormat = "txt",
    sha256: str = _SHA,
) -> inbox_jobs.Recorded:
    return await inbox_jobs.record(
        owner,
        file_name=_NAME,
        level="normal",
        stored_format=stored_format,
        sha256=sha256,
        lane=Lane.LIGHT,
        refusal=refusal,
    )


async def _row(job_id: int) -> tuple[object, ...]:
    cursor = await db.get_conn().execute(
        "SELECT state, refusal_reason, suggested_level, replaces_source_id, file_name "
        "FROM document_jobs WHERE id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return tuple(row)


async def _store_source(owner: int, version: str, level: document_store.DocumentLevel) -> int:
    source = document_store.NewSource(
        owner_entity_id=owner,
        title="Informe canario",
        file_sha256=_SHA,
        format="txt",
        level=level,
        channel="admin_local",
        loaded_at="2026-12-08T10:00:00.000000+00:00",
        loaded_by_entity_id=owner,
        pipeline_version=version,
    )
    sections = [document_store.NewSection(position=0, heading="", body=_TEXT.decode())]
    async with db.transaction() as conn:
        return await document_store.insert_source(conn, source=source, sections=sections)


async def test_a_new_file_gets_a_queued_row(owner: int) -> None:
    recorded = await _record(owner)

    assert recorded == inbox_jobs.Recorded(job_id=1, refusal=None)
    assert await _row(1) == ("queued", None, "normal", None, _NAME)


async def test_the_gate_refusal_is_passed_on_and_the_row_is_still_written(owner: int) -> None:
    recorded = await _record(owner, refusal="not_what_it_says")

    assert recorded.job_id == 1
    assert recorded.refusal == "not_what_it_says"
    assert (await _row(1))[0] == "queued"  # the caller ends it, then deletes the file


async def test_bytes_loaded_by_the_current_pipeline_are_a_duplicate(owner: int) -> None:
    await _store_source(owner, document_store.current_pipeline_version(), "normal")

    recorded = await _record(owner)

    assert recorded.refusal == DUPLICATE
    assert recorded.job_id == 1
    assert not recorded.reread


async def test_bytes_loaded_by_an_older_pipeline_make_a_re_read_that_keeps_the_level(
    owner: int,
) -> None:
    source_id = await _store_source(owner, "extractor=old", "sensitive")

    recorded = await _record(owner)

    assert recorded == inbox_jobs.Recorded(job_id=1, refusal=None, reread=True)
    assert await _row(1) == ("queued", None, "sensitive", source_id, _NAME)


async def test_a_live_job_with_the_same_bytes_blocks_the_row_and_is_the_twin(owner: int) -> None:
    first = await _record(owner)

    again = await _record(owner)

    assert again == inbox_jobs.Recorded(job_id=None, refusal=None, twin=first.job_id)


async def test_refused_bytes_never_get_a_twin(owner: int) -> None:
    await _record(owner)

    again = await _record(owner, refusal="not_what_it_says")

    assert again == inbox_jobs.Recorded(job_id=None, refusal="not_what_it_says", twin=None)


async def test_bytes_the_store_already_has_never_get_a_twin(owner: int) -> None:
    await _record(owner)
    await _store_source(owner, document_store.current_pipeline_version(), "normal")

    again = await _record(owner)

    assert again.job_id is None
    assert again.refusal == DUPLICATE
    assert again.twin is None


async def test_a_live_job_past_queued_is_not_a_twin(owner: int) -> None:
    first = await _record(owner)
    assert first.job_id is not None
    await document_jobs.advance(first.job_id, JobState.READING)

    again = await _record(owner)

    assert again.job_id is None
    assert again.twin is None


async def test_a_live_job_of_another_format_is_not_a_twin(owner: int) -> None:
    await _record(owner)

    again = await _record(owner, stored_format="pdf")

    assert again.job_id is None
    assert again.twin is None


async def test_a_database_error_leaves_the_caller_to_give_the_file_back(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = AsyncMock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(inbox_jobs, "insert_job", locked)

    with pytest.raises(sqlite3.OperationalError):
        await _record(owner)


async def test_bytes_refused_for_active_content_can_be_dropped_again(owner: int) -> None:
    """Plan 0094 (F-11): an ended job frees its hash, so the same file is processed again."""
    first = await _record(owner)
    assert first.job_id is not None
    await document_jobs.finish(first.job_id, JobState.REFUSED, reason=ACTIVE)

    again = await _record(owner)

    assert again.refusal is None
    assert again.job_id not in (None, first.job_id)


async def test_cancel_ends_the_job_with_no_reason(owner: int) -> None:
    recorded = await _record(owner)
    assert recorded.job_id is not None

    await inbox_jobs.cancel(recorded.job_id)

    assert await _row(recorded.job_id) == ("cancelled", None, "normal", None, None)


async def test_a_failed_cancel_logs_the_type_only_and_does_not_raise(
    owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        inbox_jobs, "finish", AsyncMock(side_effect=sqlite3.OperationalError("locked secret"))
    )

    with caplog.at_level(logging.WARNING, logger="server.memory.document_inbox_jobs"):
        await inbox_jobs.cancel(1)

    assert [record.getMessage() for record in caplog.records] == [
        "Document intake: a job could not be cancelled: OperationalError"
    ]
