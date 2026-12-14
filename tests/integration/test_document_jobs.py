"""The document loading queue's repository: jobs, staged units, approval (Plan 0093 Task 1).

Canary rows only: no real title, file name or text.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
import logging
import sqlite3
from typing import TYPE_CHECKING

import pytest
from server.memory import (
    document_extract,
    document_gate,
    document_jobs,
    document_sections,
    document_store,
)
from server.memory.declarative import upsert_entity
from server.memory.document_jobs import (
    REFUSAL_REASONS,
    DocumentJob,
    DocumentJobExistsError,
    JobApproval,
    JobState,
    Lane,
    NewJob,
    StagedUnit,
)
from server.memory.document_report import HOLDS_A_CODE
from server.settings import settings
from server.timestamps import parse_instant

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    import aiosqlite

pytestmark = pytest.mark.integration

_CANARY_NAME = "informe-canario.pdf"
_CANARY_TITLE = "Informe canario"
_CANARY_TEXT = "epicrisis canaria, texto de la pagina uno"
_LIGHT: frozenset[Lane] = frozenset({Lane.LIGHT})
_HEAVY: frozenset[Lane] = frozenset({Lane.HEAVY})
_BOTH: frozenset[Lane] = frozenset({Lane.LIGHT, Lane.HEAVY})


@pytest.fixture
async def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "jobs.db")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield
    finally:
        await db.close_db()
        db._conn = None


def _new(sha: str = "a", *, lane: Lane = Lane.LIGHT, replaces: int | None = None) -> NewJob:
    return NewJob(
        file_sha256=sha * 64,
        file_name=_CANARY_NAME,
        format="pdf",
        lane=lane,
        suggested_level="normal",
        units_total=3,
        replaces_source_id=replaces,
    )


async def _insert(new: NewJob) -> int:
    async with db.transaction() as conn:
        return await document_jobs.insert_job(conn, new)


async def _approve(job_id: int, *, when: date | None = None) -> None:
    approval = JobApproval(title=_CANARY_TITLE, level="sensitive", document_date=when)
    async with db.transaction() as conn:
        await document_jobs.approve(conn, job_id, approval)


async def _read_job(sha: str = "a", *, lane: Lane = Lane.LIGHT) -> int:
    """A job moved to ``read`` with one staged unit."""
    job_id = await _insert(_new(sha, lane=lane))
    claimed = await document_jobs.claim_next(frozenset({lane}))
    assert claimed is not None
    assert claimed.id == job_id
    await document_jobs.stage_unit(job_id, 0, _CANARY_TEXT, 0.9)
    await document_jobs.advance(job_id, JobState.READ)
    return job_id


async def _unit_rows(job_id: int) -> int:
    cursor = await db.get_conn().execute(
        "SELECT COUNT(*) FROM document_job_units WHERE job_id = ?", (job_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    return 0 if row is None else int(row[0])


async def _only_job(job_id: int) -> DocumentJob:
    jobs = [job for job in await document_jobs.live_jobs() if job.id == job_id]
    assert len(jobs) == 1
    return jobs[0]


async def _state_of(job_id: int) -> str:
    cursor = await db.get_conn().execute("SELECT state FROM document_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return str(row[0])


async def _row(job_id: int, columns: str) -> tuple[object, ...]:
    cursor = await db.get_conn().execute(
        f"SELECT {columns} FROM document_jobs WHERE id = ?",  # noqa: S608
        (job_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return tuple(row)


# --- insert and list ---------------------------------------------------------------------------


async def test_insert_job_queues_it_with_both_times_set(queue: None) -> None:
    job_id = await _insert(_new())

    job = await _only_job(job_id)
    assert job.state == JobState.QUEUED
    assert (job.lane, job.format, job.suggested_level) == (Lane.LIGHT, "pdf", "normal")
    assert (job.units_total, job.units_done, job.unit_failures) == (3, 0, 0)
    assert job.file_name == _CANARY_NAME
    assert (job.title, job.level, job.document_date, job.refusal_reason) == (None,) * 4
    cursor = await db.get_conn().execute(
        "SELECT created_at, updated_at FROM document_jobs WHERE id = ?", (job_id,)
    )
    created, updated = await cursor.fetchone() or ("", "")
    await cursor.close()
    assert parse_instant(created) == parse_instant(updated)


async def test_the_same_file_twice_among_live_jobs_is_refused(queue: None) -> None:
    await _insert(_new())
    with pytest.raises(DocumentJobExistsError):
        await _insert(_new())


async def test_a_malformed_hash_is_a_constraint_error_not_a_duplicate(queue: None) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await _insert(replace(_new(), file_sha256="short"))


async def test_a_finished_job_frees_its_file_for_a_new_one(queue: None) -> None:
    first = await _insert(_new())
    await document_jobs.finish(first, JobState.CANCELLED)

    second = await _insert(_new())

    assert second != first
    assert [job.id for job in await document_jobs.live_jobs()] == [second]


async def test_live_jobs_lists_only_the_unfinished_in_id_order(queue: None) -> None:
    first = await _insert(_new("1"))
    second = await _insert(_new("2"))
    third = await _insert(_new("3"))
    await document_jobs.finish(second, JobState.CANCELLED)

    assert [job.id for job in await document_jobs.live_jobs()] == [first, third]


async def test_a_job_can_name_the_source_it_replaces(queue: None) -> None:
    owner = await upsert_entity(name="Canary Owner", type="person")
    async with db.transaction() as conn:
        source_id = await document_store.insert_source(
            conn,
            source=document_store.NewSource(
                owner_entity_id=owner,
                title=_CANARY_TITLE,
                file_sha256="9" * 64,
                format="md",
                level="normal",
                channel="admin_local",
                loaded_at="2026-12-08T10:00:00.000000+00:00",
                loaded_by_entity_id=owner,
            ),
            sections=[document_store.NewSection(position=0, heading="", body=_CANARY_TEXT)],
        )

    job_id = await _insert(_new(replaces=source_id))

    assert (await _only_job(job_id)).replaces_source_id == source_id


def test_no_repr_shows_a_title_a_file_name_or_a_text() -> None:
    new = _new()
    approval = JobApproval(title=_CANARY_TITLE, level="normal")
    unit = StagedUnit(unit_index=0, text=_CANARY_TEXT, ocr_confidence=None)
    job = DocumentJob(
        id=1,
        file_sha256="a" * 64,
        file_name=_CANARY_NAME,
        format="pdf",
        lane=Lane.LIGHT,
        suggested_level="normal",
        state=JobState.APPROVED,
        units_total=1,
        units_done=1,
        unit_failures=0,
        refusal_reason=None,
        replaces_source_id=None,
        title=_CANARY_TITLE,
        level="normal",
        document_date=None,
    )
    shown = " ".join(repr(value) for value in (new, approval, unit, job))
    for secret in (_CANARY_NAME, _CANARY_TITLE, _CANARY_TEXT):
        assert secret not in shown


# --- claim -------------------------------------------------------------------------------------


async def test_claim_next_moves_the_oldest_queued_job_to_reading(queue: None) -> None:
    first = await _insert(_new("1"))
    second = await _insert(_new("2"))

    claimed = await document_jobs.claim_next(_BOTH)

    assert claimed is not None
    assert (claimed.id, claimed.state) == (first, JobState.READING)
    assert await _state_of(first) == "reading"
    assert await _state_of(second) == "queued"


async def test_claim_next_resumes_a_reading_job_before_a_queued_one(queue: None) -> None:
    older = await _insert(_new("1"))
    newer = await _insert(_new("2"))
    await document_jobs.claim_next(_BOTH)  # a restart leaves `older` in reading
    queued_later = await _insert(_new("3"))

    resumed = await document_jobs.claim_next(_BOTH)

    assert resumed is not None
    assert (resumed.id, resumed.state) == (older, JobState.READING)
    assert await _state_of(newer) == "queued"
    assert await _state_of(queued_later) == "queued"


async def test_claim_next_resumes_a_newer_reading_job_before_an_older_queued_one(
    queue: None,
) -> None:
    older = await _insert(_new("1", lane=Lane.HEAVY))
    newer = await _insert(_new("2", lane=Lane.LIGHT))
    await document_jobs.claim_next(_LIGHT)  # `newer` is reading; `older` waits in the heavy lane

    resumed = await document_jobs.claim_next(_BOTH)

    assert resumed is not None
    assert resumed.id == newer
    assert await _state_of(older) == "queued"


async def test_claim_next_resumes_the_oldest_of_several_reading_jobs(queue: None) -> None:
    heavy = await _insert(_new("1", lane=Lane.HEAVY))
    light = await _insert(_new("2", lane=Lane.LIGHT))
    await document_jobs.claim_next(_LIGHT)  # the newer job starts first
    await document_jobs.claim_next(_HEAVY)

    resumed = await document_jobs.claim_next(_BOTH)
    light_only = await document_jobs.claim_next(_LIGHT)

    assert resumed is not None
    assert resumed.id == heavy
    assert light_only is not None
    assert light_only.id == light


async def test_claim_next_opens_a_write_transaction_only_to_move_a_queued_job(
    queue: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[None] = []
    real = db.transaction

    def counting(**kwargs: bool) -> object:
        opened.append(None)
        return real(**kwargs)

    monkeypatch.setattr(db, "transaction", counting)
    assert await document_jobs.claim_next(_BOTH) is None  # nothing waits
    assert opened == []
    await _insert(_new())  # one write transaction of its own
    assert len(opened) == 1
    assert await document_jobs.claim_next(_HEAVY) is None  # another lane
    assert len(opened) == 1
    assert await document_jobs.claim_next(_LIGHT) is not None  # moves it: one transaction
    assert len(opened) == 2
    assert await document_jobs.claim_next(_LIGHT) is not None  # a resume: none
    assert len(opened) == 2


async def test_claim_next_only_takes_the_lanes_it_is_given(queue: None) -> None:
    heavy = await _insert(_new("1", lane=Lane.HEAVY))
    light = await _insert(_new("2", lane=Lane.LIGHT))

    claimed_light = await document_jobs.claim_next(_LIGHT)
    claimed_light_again = await document_jobs.claim_next(_LIGHT)
    claimed_heavy = await document_jobs.claim_next(_HEAVY)

    assert claimed_light is not None
    assert claimed_light.id == light
    assert claimed_light_again is not None
    assert claimed_light_again.id == light  # still reading: resumed, not a new claim
    assert claimed_heavy is not None
    assert claimed_heavy.id == heavy


async def test_claim_next_returns_none_when_nothing_waits(queue: None) -> None:
    assert await document_jobs.claim_next(_BOTH) is None
    await _insert(_new(lane=Lane.HEAVY))
    assert await document_jobs.claim_next(_LIGHT) is None
    assert await document_jobs.claim_next(frozenset()) is None


async def test_claim_next_does_not_return_a_read_job(queue: None) -> None:
    await _read_job()
    assert await document_jobs.claim_next(_BOTH) is None


# --- staged units ------------------------------------------------------------------------------


async def test_stage_unit_is_an_upsert_and_counts_the_units_done(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_BOTH)

    await document_jobs.stage_unit(job_id, 1, "segunda", None)
    await document_jobs.stage_unit(job_id, 0, "primera", 0.5)
    await document_jobs.stage_unit(job_id, 1, "segunda, de nuevo", 0.25)

    assert await document_jobs.staged_units(job_id) == [
        StagedUnit(unit_index=0, text="primera", ocr_confidence=0.5),
        StagedUnit(unit_index=1, text="segunda, de nuevo", ocr_confidence=0.25),
    ]
    assert (await _only_job(job_id)).units_done == 2


async def test_stage_unit_refuses_a_job_that_is_not_reading(queue: None) -> None:
    read = await _read_job("2")
    queued = await _insert(_new("1"))
    with pytest.raises(ValueError, match="reading"):
        await document_jobs.stage_unit(queued, 0, "texto", None)
    with pytest.raises(ValueError, match="reading"):
        await document_jobs.stage_unit(read, 1, "texto", None)
    with pytest.raises(ValueError, match="no such job"):
        await document_jobs.stage_unit(9999, 0, "texto", None)
    assert await _unit_rows(queued) == 0


async def test_stage_unit_refuses_a_confidence_outside_zero_and_one(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_BOTH)
    with pytest.raises(ValueError, match="confidence"):
        await document_jobs.stage_unit(job_id, 0, "texto", 1.5)
    assert await _unit_rows(job_id) == 0


async def test_staged_units_of_a_job_without_units_is_empty(queue: None) -> None:
    job_id = await _insert(_new())
    assert await document_jobs.staged_units(job_id) == []


# --- advance -----------------------------------------------------------------------------------


async def test_advance_walks_a_job_from_reading_to_read(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_BOTH)

    await document_jobs.advance(job_id, JobState.READ)

    assert await _state_of(job_id) == "read"
    assert await _unit_rows(job_id) == 0


@pytest.mark.parametrize(
    ("target"),
    [JobState.READ, JobState.QUEUED, JobState.STORED],
)
async def test_advance_refuses_an_illegal_transition_from_queued(
    queue: None, target: JobState
) -> None:
    job_id = await _insert(_new())
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.advance(job_id, target)
    assert await _state_of(job_id) == "queued"


async def test_advance_refuses_to_approve_or_to_start_a_read_job_again(queue: None) -> None:
    job_id = await _read_job()
    with pytest.raises(ValueError, match="approve"):
        await document_jobs.advance(job_id, JobState.APPROVED)
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.advance(job_id, JobState.READING)
    assert await _state_of(job_id) == "read"


async def test_advance_refuses_to_start_a_job_that_is_already_reading(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_BOTH)
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.advance(job_id, JobState.READING)
    assert await _state_of(job_id) == "reading"


async def test_advance_refuses_a_job_that_does_not_exist(queue: None) -> None:
    with pytest.raises(ValueError, match="no such job"):
        await document_jobs.advance(9999, JobState.READING)


async def test_a_refusal_needs_a_closed_reason(queue: None) -> None:
    job_id = await _insert(_new())
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.advance(job_id, JobState.REFUSED)
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.advance(job_id, JobState.REFUSED, reason="un motivo inventado")
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.advance(job_id, JobState.READING, reason=document_gate.UNREADABLE)
    assert await _state_of(job_id) == "queued"


@pytest.mark.parametrize("reason", [document_gate.NO_TEXT, *sorted(REFUSAL_REASONS)])
async def test_a_refusal_accepts_a_gate_reason_and_a_queue_reason(queue: None, reason: str) -> None:
    job_id = await _read_job()

    await document_jobs.advance(job_id, JobState.REFUSED, reason=reason)

    cursor = await db.get_conn().execute(
        "SELECT state, refusal_reason FROM document_jobs WHERE id = ?", (job_id,)
    )
    assert tuple(await cursor.fetchone() or ()) == ("refused", reason)
    await cursor.close()


async def test_advance_to_a_final_state_also_deletes_the_units(queue: None) -> None:
    job_id = await _read_job()
    assert await _unit_rows(job_id) == 1

    await document_jobs.advance(job_id, JobState.CANCELLED)

    assert await _state_of(job_id) == "cancelled"
    assert await _unit_rows(job_id) == 0


# --- approve -----------------------------------------------------------------------------------


async def test_approve_moves_a_read_job_to_approved_with_its_title_level_and_date(
    queue: None,
) -> None:
    job_id = await _read_job()

    await _approve(job_id, when=date(2026, 3, 14))

    job = await _only_job(job_id)
    assert job.state == JobState.APPROVED
    assert (job.title, job.level, job.document_date) == (
        _CANARY_TITLE,
        "sensitive",
        date(2026, 3, 14),
    )
    assert await _unit_rows(job_id) == 1  # the text stays until the job is stored


async def test_approve_without_a_date_leaves_it_empty(queue: None) -> None:
    job_id = await _read_job()
    await _approve(job_id)
    assert (await _only_job(job_id)).document_date is None


async def test_approve_refuses_a_job_that_is_not_read(queue: None) -> None:
    approved = await _read_job("2")
    queued = await _insert(_new("1"))
    with pytest.raises(ValueError, match="cannot move"):
        await _approve(queued)
    await _approve(approved)
    with pytest.raises(ValueError, match="cannot move"):
        await _approve(approved)
    with pytest.raises(ValueError, match="no such job"):
        await _approve(9999)
    assert await _state_of(queued) == "queued"


async def test_approve_is_refused_on_a_cancelled_job(queue: None) -> None:
    job_id = await _read_job()
    await document_jobs.finish(job_id, JobState.CANCELLED)
    with pytest.raises(ValueError, match="cannot move"):
        await _approve(job_id)
    assert await _row(job_id, "state, title") == ("cancelled", None)


async def test_approve_updates_only_a_job_that_is_still_read(
    queue: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost race: the state read says ``read`` but the row is already cancelled."""
    job_id = await _read_job()
    await document_jobs.finish(job_id, JobState.CANCELLED)

    async def stale(*_args: object) -> JobState:
        return JobState.READ

    monkeypatch.setattr(document_jobs, "_require_move", stale)
    with pytest.raises(ValueError, match="cannot move"):
        await _approve(job_id)
    assert await _row(job_id, "state, title, level") == ("cancelled", None, None)


async def _approve_then_fail(job_id: int) -> None:
    async with db.transaction() as conn:
        await document_jobs.approve(conn, job_id, JobApproval(title=_CANARY_TITLE, level="normal"))
        raise RuntimeError("rolled back")


async def test_approve_runs_inside_the_callers_transaction(queue: None) -> None:
    job_id = await _read_job()

    with pytest.raises(RuntimeError, match="rolled back"):
        await _approve_then_fail(job_id)

    assert await _state_of(job_id) == "read"


# --- finish ------------------------------------------------------------------------------------


async def test_finish_stores_an_approved_job_and_deletes_its_units(queue: None) -> None:
    job_id = await _read_job()
    await _approve(job_id)

    await document_jobs.finish(job_id, JobState.STORED)

    assert await _state_of(job_id) == "stored"
    assert await _unit_rows(job_id) == 0
    assert await document_jobs.live_jobs() == []


async def test_finish_refuses_a_state_that_is_not_final(queue: None) -> None:
    job_id = await _read_job()
    for state in (JobState.QUEUED, JobState.READING, JobState.READ, JobState.APPROVED):
        with pytest.raises(ValueError, match="final"):
            await document_jobs.finish(job_id, state)
    assert await _unit_rows(job_id) == 1


async def test_finish_stored_only_follows_approved(queue: None) -> None:
    job_id = await _read_job()
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.finish(job_id, JobState.STORED)
    assert await _state_of(job_id) == "read"
    assert await _unit_rows(job_id) == 1


async def test_finish_refuses_a_job_that_already_ended(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.finish(job_id, JobState.CANCELLED)
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.finish(job_id, JobState.CANCELLED)
    with pytest.raises(ValueError, match="cannot move"):
        await document_jobs.advance(job_id, JobState.READING)


async def test_finish_can_cancel_any_live_job(queue: None) -> None:
    read = await _read_job("3")
    approved = await _read_job("4")
    await _approve(approved)
    reading = await _insert(_new("2"))
    await document_jobs.claim_next(_LIGHT)  # claims `reading`, the oldest queued
    queued = await _insert(_new("1"))

    for job_id in (queued, reading, read, approved):
        await document_jobs.finish(job_id, JobState.CANCELLED)

    assert await document_jobs.live_jobs() == []
    assert await _unit_rows(read) == await _unit_rows(approved) == 0


async def test_finish_refuses_with_a_reason_and_keeps_it(queue: None) -> None:
    job_id = await _insert(_new())

    await document_jobs.finish(job_id, JobState.REFUSED, reason=document_jobs.DUPLICATE)

    cursor = await db.get_conn().execute(
        "SELECT refusal_reason FROM document_jobs WHERE id = ?", (job_id,)
    )
    assert tuple(await cursor.fetchone() or ()) == (document_jobs.DUPLICATE,)
    await cursor.close()
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.finish(
            await _insert(_new("2")), JobState.REFUSED, reason="otro motivo inventado"
        )


async def test_a_cancellation_may_carry_a_closed_reason_and_a_refusal_must(queue: None) -> None:
    job_id = await _insert(_new())
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.finish(job_id, JobState.CANCELLED, reason="un motivo inventado")
    assert await _state_of(job_id) == "queued"

    await document_jobs.finish(job_id, JobState.CANCELLED, reason=document_gate.TOO_SLOW)

    assert await _row(job_id, "state, refusal_reason") == ("cancelled", document_gate.TOO_SLOW)
    plain = await _insert(_new("2"))
    await document_jobs.finish(plain, JobState.CANCELLED)
    assert await _row(plain, "state, refusal_reason") == ("cancelled", None)


async def test_only_a_final_state_carries_a_reason(queue: None) -> None:
    job_id = await _insert(_new())
    with pytest.raises(ValueError, match="reason"):
        await document_jobs.advance(job_id, JobState.READING, reason=document_gate.TOO_SLOW)
    assert await _state_of(job_id) == "queued"


async def test_finish_checkpoints_the_log_until_it_is_done(
    queue: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0038 decision 4: the deletion retries the checkpoint, never a single shot."""
    calls: list[str] = []

    async def until_done() -> bool:
        calls.append("until_done")
        return True

    async def single_shot() -> bool:
        calls.append("single_shot")
        return True

    monkeypatch.setattr(db, "checkpoint_wal_until_done", until_done)
    monkeypatch.setattr(db, "checkpoint_wal", single_shot)
    with_units = await _read_job("1")
    await document_jobs.finish(with_units, JobState.CANCELLED)
    without_units = await _insert(_new("2"))
    await document_jobs.finish(without_units, JobState.REFUSED, reason=document_gate.UNREADABLE)
    approved = await _read_job("3")
    await _approve(approved, when=date(2026, 3, 14))
    await document_jobs.advance(approved, JobState.CANCELLED)

    assert calls == ["until_done"] * 3  # also a job with no units: its name is erased too


@pytest.mark.parametrize("end", [JobState.STORED, JobState.REFUSED, JobState.CANCELLED])
async def test_an_ended_job_keeps_no_name_title_or_date(queue: None, end: JobState) -> None:
    job_id = await _read_job()
    await _approve(job_id, when=date(2026, 3, 14))
    assert await _row(job_id, "file_name, title, document_date") == (
        _CANARY_NAME,
        _CANARY_TITLE,
        "2026-03-14",
    )
    reason = document_gate.UNREADABLE if end is JobState.REFUSED else None

    await document_jobs.finish(job_id, end, reason=reason)

    assert await _row(job_id, "file_name, title, document_date") == (None, None, None)
    state, hash_, lane, fmt, level, total, done, why = await _row(
        job_id,
        "state, file_sha256, lane, format, level, units_total, units_done, refusal_reason",
    )
    assert (state, hash_, lane, fmt, level, total, done, why) == (
        end.value,
        "a" * 64,
        "light",
        "pdf",
        "sensitive",
        3,
        1,
        reason,
    )
    cursor = await db.get_conn().execute("SELECT * FROM document_jobs WHERE id = ?", (job_id,))
    shown = repr(tuple(await cursor.fetchone() or ()))
    await cursor.close()
    for secret in (_CANARY_NAME, _CANARY_TITLE, "2026-03-14"):
        assert secret not in shown


async def test_a_job_ended_before_it_was_read_keeps_no_name_either(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.finish(job_id, JobState.CANCELLED)
    assert await _row(job_id, "file_name, title, document_date") == (None, None, None)


# --- the document date, on the store -----------------------------------------------------------


async def test_insert_source_writes_the_document_date_or_null(queue: None) -> None:
    owner = await upsert_entity(name="Canary Owner", type="person")

    def source(sha: str, when: date | None) -> document_store.NewSource:
        return document_store.NewSource(
            owner_entity_id=owner,
            title=_CANARY_TITLE,
            file_sha256=sha * 64,
            format="md",
            level="normal",
            channel="admin_local",
            loaded_at="2026-12-08T10:00:00.000000+00:00",
            loaded_by_entity_id=owner,
            document_date=when,
        )

    sections = [document_store.NewSection(position=0, heading="", body=_CANARY_TEXT)]
    async with db.transaction() as conn:
        dated = await document_store.insert_source(
            conn, source=source("1", date(2026, 3, 14)), sections=sections
        )
        undated = await document_store.insert_source(
            conn, source=source("2", None), sections=sections
        )

    cursor = await db.get_conn().execute(
        "SELECT id, document_date FROM document_sources ORDER BY id"
    )
    assert [tuple(row) for row in await cursor.fetchall()] == [
        (dated, "2026-03-14"),
        (undated, None),
    ]
    await cursor.close()


# --- logs --------------------------------------------------------------------------------------


async def test_every_state_change_logs_closed_fields_and_never_a_title_or_text(
    queue: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_jobs")

    job_id = await _read_job()
    await _approve(job_id, when=date(2026, 3, 14))
    await document_jobs.finish(job_id, JobState.STORED)
    refused = await _insert(_new("2"))
    await document_jobs.finish(refused, JobState.REFUSED, reason=document_gate.UNREADABLE)

    changes = [
        (fields["job_id"], fields["from_state"], fields["to_state"], fields["reason"])
        for fields in (vars(record) for record in caplog.records)
        if fields.get("event") == "document.job"
    ]
    assert changes == [
        (job_id, None, "queued", None),
        (job_id, "queued", "reading", None),
        (job_id, "reading", "read", None),
        (job_id, "read", "approved", None),
        (job_id, "approved", "stored", None),
        (refused, None, "queued", None),
        (refused, "queued", "refused", document_gate.UNREADABLE),
    ]
    logged = " ".join(record.getMessage() for record in caplog.records) + " ".join(
        repr(vars(record)) for record in caplog.records
    )
    for secret in (_CANARY_NAME, _CANARY_TITLE, _CANARY_TEXT):
        assert secret not in logged


# --- what the worker needs (Plan 0093 Task 5) --------------------------------------------------


async def _flag_of(job_id: int) -> bool:
    return bool((await _only_job(job_id)).read_now)


async def test_a_new_job_is_not_marked_to_read_now(queue: None) -> None:
    job_id = await _insert(_new())

    assert await _flag_of(job_id) is False


async def test_mark_now_sets_the_flag_inside_the_callers_transaction(queue: None) -> None:
    job_id = await _insert(_new(lane=Lane.HEAVY))

    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, job_id)
    async with db.transaction() as conn:  # marking twice is no error
        await document_jobs.mark_now(conn, job_id)

    assert await _flag_of(job_id) is True
    assert await _state_of(job_id) == "queued"


async def _mark_then_fail(job_id: int) -> None:
    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, job_id)
        raise RuntimeError("rollback")


async def test_mark_now_is_rolled_back_with_the_callers_transaction(queue: None) -> None:
    job_id = await _insert(_new(lane=Lane.HEAVY))

    with pytest.raises(RuntimeError, match="rollback"):
        await _mark_then_fail(job_id)

    assert await _flag_of(job_id) is False


async def test_mark_now_marks_a_job_that_is_reading_too(queue: None) -> None:
    job_id = await _insert(_new(lane=Lane.HEAVY))
    await document_jobs.claim_next(_HEAVY)

    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, job_id)

    assert await _flag_of(job_id) is True


async def test_mark_now_refuses_a_job_that_is_read_ended_or_missing(queue: None) -> None:
    read = await _read_job("1")
    ended = await _insert(_new("2"))
    await document_jobs.finish(ended, JobState.CANCELLED)

    for job_id, message in ((read, "read"), (ended, "cancelled"), (9999, "no such job")):
        with pytest.raises(ValueError, match=message):
            async with db.transaction() as conn:
                await document_jobs.mark_now(conn, job_id)


async def test_set_lane_moves_a_job_that_is_being_read(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_LIGHT)

    await document_jobs.set_lane(job_id, Lane.HEAVY)

    job = await _only_job(job_id)
    assert (job.lane, job.state) == (Lane.HEAVY, JobState.READING)
    assert await document_jobs.claim_next(_LIGHT) is None
    resumed = await document_jobs.claim_next(_HEAVY)
    assert resumed is not None
    assert resumed.id == job_id


async def test_set_lane_refuses_a_job_that_is_not_live_for_reading(queue: None) -> None:
    read = await _read_job("1")
    with pytest.raises(ValueError, match="read"):
        await document_jobs.set_lane(read, Lane.HEAVY)
    with pytest.raises(ValueError, match="no such job"):
        await document_jobs.set_lane(9999, Lane.HEAVY)


async def test_count_unit_failure_counts_at_the_same_unit_and_returns_the_total(
    queue: None,
) -> None:
    first = await _insert(_new("1"))
    second = await _insert(_new("2"))
    await document_jobs.claim_next(_LIGHT)

    assert await document_jobs.count_unit_failure(first) == 1
    assert await document_jobs.count_unit_failure(first) == 2
    with pytest.raises(ValueError, match="reading"):
        await document_jobs.count_unit_failure(second)  # still queued

    assert (await _only_job(first)).unit_failures == 2
    assert (await _only_job(second)).unit_failures == 0


async def test_staging_a_new_unit_clears_the_failures_in_the_same_write(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_LIGHT)
    await document_jobs.stage_unit(job_id, 0, "primera", None)
    await document_jobs.count_unit_failure(job_id)
    await document_jobs.count_unit_failure(job_id)

    await document_jobs.stage_unit(job_id, 1, "segunda", None)  # the job got past the failed unit

    job = await _only_job(job_id)
    assert (job.units_done, job.unit_failures) == (2, 0)
    assert await document_jobs.count_unit_failure(job_id) == 1  # the next failure is the first


async def test_staging_a_unit_again_keeps_the_failures(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_LIGHT)
    await document_jobs.stage_unit(job_id, 0, "primera", None)
    await document_jobs.count_unit_failure(job_id)

    await document_jobs.stage_unit(job_id, 0, "primera, de nuevo", 0.5)  # an upsert: no progress

    job = await _only_job(job_id)
    assert (job.units_done, job.unit_failures) == (1, 1)


def test_now_utc_is_an_aware_utc_instant() -> None:
    moment = document_jobs.now_utc()

    assert moment.tzinfo is not None
    assert moment.utcoffset() == timedelta(0)


async def test_set_units_total_records_what_the_child_counted(queue: None) -> None:
    job_id = await _insert(_new())
    await document_jobs.claim_next(_LIGHT)

    await document_jobs.set_units_total(job_id, 42)

    assert (await _only_job(job_id)).units_total == 42
    with pytest.raises(ValueError, match="units"):
        await document_jobs.set_units_total(job_id, -1)


async def test_claim_next_takes_a_heavy_job_only_when_it_is_marked_now(queue: None) -> None:
    unmarked = await _insert(_new("1", lane=Lane.HEAVY))
    marked = await _insert(_new("2", lane=Lane.HEAVY))
    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, marked)

    claimed = await document_jobs.claim_next(_LIGHT, only_marked=_HEAVY)
    again = await document_jobs.claim_next(_LIGHT, only_marked=_HEAVY)

    assert claimed is not None
    assert claimed.id == marked  # the older, unmarked one waits for the window
    assert again is not None
    assert again.id == marked  # a resume: it is reading now
    assert await _state_of(unmarked) == "queued"


async def test_claim_next_does_not_resume_an_unmarked_heavy_job_outside_its_lanes(
    queue: None,
) -> None:
    heavy = await _insert(_new("1", lane=Lane.HEAVY))
    light = await _insert(_new("2", lane=Lane.LIGHT))
    await document_jobs.claim_next(_HEAVY)  # a window that has closed left it reading

    claimed = await document_jobs.claim_next(_LIGHT, only_marked=_HEAVY)

    assert claimed is not None
    assert claimed.id == light
    assert await _state_of(heavy) == "reading"


async def test_claim_next_with_the_heavy_lane_open_ignores_the_mark(queue: None) -> None:
    heavy = await _insert(_new("1", lane=Lane.HEAVY))

    claimed = await document_jobs.claim_next(_BOTH, only_marked=_HEAVY)

    assert claimed is not None
    assert claimed.id == heavy


async def test_claim_next_skips_the_formats_and_the_ids_it_is_told_to(queue: None) -> None:
    audio = await _insert(
        NewJob("1" * 64, _CANARY_NAME, "audio", Lane.LIGHT, "normal", units_total=0)
    )
    broken = await _insert(_new("2"))
    fine = await _insert(_new("3"))

    claimed = await document_jobs.claim_next(
        _LIGHT, skip_formats=frozenset({"audio"}), skip_ids=frozenset({broken})
    )

    assert claimed is not None
    assert claimed.id == fine
    assert await _state_of(audio) == "queued"
    assert await _state_of(broken) == "queued"


def test_the_worker_refusal_reasons_are_closed_and_distinct() -> None:
    reasons = (
        document_jobs.ORIGINAL_MISSING,
        document_jobs.ORIGINAL_CHANGED,
        document_jobs.UNREADABLE_PAGES,
    )

    assert len(set(reasons)) == len(reasons)
    assert set(reasons) <= REFUSAL_REASONS
    assert document_sections.TOO_LONG in REFUSAL_REASONS
    assert document_extract.TOO_HEAVY in REFUSAL_REASONS
    assert not set(reasons) & document_gate.CLOSED_REASONS
    for reason in reasons:
        assert reason.endswith(".")
        assert "vos" not in reason.split()  # tuteo neutro, never voseo


# --- the owner's side of the queue (Plan 0093 Task 7) ------------------------------------------

_OLD = "2026-01-01T00:00:00.000000+00:00"


async def _source(sha: str) -> int:
    """A stored source of an invented owner, for a job to replace."""
    owner = await upsert_entity(name=f"Canary Owner {sha}", type="person")
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn,
            source=document_store.NewSource(
                owner_entity_id=owner,
                title=_CANARY_TITLE,
                file_sha256=sha * 64,
                format="md",
                level="normal",
                channel="admin_local",
                loaded_at="2026-12-08T10:00:00.000000+00:00",
                loaded_by_entity_id=owner,
            ),
            sections=[document_store.NewSection(position=0, heading="", body=_CANARY_TEXT)],
        )


async def _set_updated(job_id: int, instant: str) -> None:
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE document_jobs SET updated_at = ? WHERE id = ?", (instant, job_id)
        )


async def test_a_job_carries_the_times_it_was_made_and_last_changed(queue: None) -> None:
    job_id = await _insert(_new())

    job = await _only_job(job_id)

    assert job.created_at is not None
    assert job.updated_at is not None
    assert job.created_at == job.updated_at
    assert job.created_at.utcoffset() is not None


async def test_approve_with_the_displayed_hash_and_units_goes_through(queue: None) -> None:
    job_id = await _read_job()
    expected = document_jobs.ExpectedJob(file_sha256="a" * 64, units_done=1)

    async with db.transaction() as conn:
        await document_jobs.approve(
            conn, job_id, JobApproval(title=_CANARY_TITLE, level="normal"), expect=expected
        )

    assert await _state_of(job_id) == "approved"


@pytest.mark.parametrize(
    "expected",
    [
        document_jobs.ExpectedJob(file_sha256="b" * 64, units_done=1),
        document_jobs.ExpectedJob(file_sha256="a" * 64, units_done=2),
    ],
)
async def test_approve_refuses_a_job_whose_hash_or_units_changed_since_the_display(
    queue: None, expected: document_jobs.ExpectedJob
) -> None:
    job_id = await _read_job()

    with pytest.raises(ValueError, match="changed"):
        async with db.transaction() as conn:
            await document_jobs.approve(
                conn, job_id, JobApproval(title=_CANARY_TITLE, level="normal"), expect=expected
            )

    assert await _row(job_id, "state, title") == ("read", None)


async def test_approve_records_the_source_a_new_version_replaces(queue: None) -> None:
    source_id = await _source("1")
    job_id = await _read_job()

    async with db.transaction() as conn:
        await document_jobs.approve(
            conn,
            job_id,
            JobApproval(title=_CANARY_TITLE, level="normal", replaces_source_id=source_id),
        )

    assert (await _only_job(job_id)).replaces_source_id == source_id


async def test_approve_keeps_the_source_a_re_read_already_replaces(queue: None) -> None:
    source_id = await _source("1")
    job_id = await _insert(_new(replaces=source_id))
    await document_jobs.claim_next(_LIGHT)
    await document_jobs.stage_unit(job_id, 0, _CANARY_TEXT, None)
    await document_jobs.advance(job_id, JobState.READ)

    await _approve(job_id)

    assert (await _only_job(job_id)).replaces_source_id == source_id


async def test_finish_audits_in_the_same_transaction(queue: None) -> None:
    job_id = await _read_job()
    seen: list[str] = []

    async def audit(conn: aiosqlite.Connection) -> None:
        cursor = await conn.execute("SELECT state FROM document_jobs WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        await cursor.close()
        seen.append(str(row[0]) if row else "")

    await document_jobs.finish(job_id, JobState.CANCELLED, audit=audit)

    assert seen == ["cancelled"]  # the hook saw the job already ended, inside the transaction


async def test_a_failing_audit_rolls_the_ending_back(queue: None) -> None:
    job_id = await _read_job()

    async def audit(_conn: aiosqlite.Connection) -> None:
        raise RuntimeError("audit failed")

    with pytest.raises(RuntimeError, match="audit failed"):
        await document_jobs.finish(job_id, JobState.CANCELLED, audit=audit)

    assert await _state_of(job_id) == "read"
    assert await _unit_rows(job_id) == 1


async def test_the_review_expiry_and_the_secret_code_are_closed_refusal_reasons(
    queue: None,
) -> None:
    for sha, reason in (("1", document_jobs.REVIEW_EXPIRED), ("2", HOLDS_A_CODE)):
        job_id = await _read_job(sha)
        await document_jobs.finish(job_id, JobState.REFUSED, reason=reason)
        assert (await _row(job_id, "state, refusal_reason")) == ("refused", reason)
    assert document_jobs.REVIEW_EXPIRED in REFUSAL_REASONS


async def test_read_older_than_lists_only_read_jobs_not_changed_since_the_cutoff(
    queue: None,
) -> None:
    old = await _read_job("1")
    fresh = await _read_job("2")
    old_queued = await _insert(_new("3"))
    await _set_updated(old, _OLD)
    await _set_updated(old_queued, _OLD)

    stale = await document_jobs.read_older_than("2026-06-01T00:00:00.000000+00:00")

    assert [job.id for job in stale] == [old]
    assert fresh not in [job.id for job in stale]


async def test_recent_ended_lists_refused_and_cancelled_jobs_with_a_reason_since_a_time(
    queue: None,
) -> None:
    refused = await _read_job("1")
    await document_jobs.finish(refused, JobState.REFUSED, reason=document_gate.UNREADABLE)
    expired = await _read_job("2")
    await document_jobs.finish(expired, JobState.CANCELLED, reason=document_jobs.REVIEW_EXPIRED)
    by_owner = await _read_job("3")
    await document_jobs.finish(by_owner, JobState.CANCELLED)  # no reason: nothing to show
    long_ago = await _read_job("4")
    await document_jobs.finish(long_ago, JobState.REFUSED, reason=document_gate.UNREADABLE)
    await _set_updated(long_ago, _OLD)
    still_live = await _read_job("5")

    recent = await document_jobs.recent_ended("2026-06-01T00:00:00.000000+00:00")

    assert [(job.id, job.state, job.refusal_reason) for job in recent] == [
        (refused, JobState.REFUSED, document_gate.UNREADABLE),
        (expired, JobState.CANCELLED, document_jobs.REVIEW_EXPIRED),
    ]
    assert all(job.file_name is None and job.title is None for job in recent)
    assert still_live not in [job.id for job in recent]


async def test_finished_ids_names_the_refused_and_cancelled_among_the_ids_asked(
    queue: None,
) -> None:
    cancelled = await _read_job("1")
    await document_jobs.finish(cancelled, JobState.CANCELLED)
    refused = await _read_job("2")
    await document_jobs.finish(refused, JobState.REFUSED, reason=document_gate.UNREADABLE)
    live = await _read_job("3")
    approved = await _read_job("4")
    await _approve(approved)

    found = await document_jobs.finished_ids([cancelled, refused, live, approved, 9999])

    assert found == {cancelled, refused}
    assert await document_jobs.finished_ids([]) == set()


async def test_ended_ids_adds_the_stored_jobs_to_the_refused_and_cancelled(queue: None) -> None:
    cancelled = await _read_job("1")
    await document_jobs.finish(cancelled, JobState.CANCELLED)
    stored = await _read_job("2")
    await _approve(stored)
    await document_jobs.finish(stored, JobState.STORED)
    approved = await _read_job("3")
    await _approve(approved)

    found = await document_jobs.ended_ids([cancelled, stored, approved, 9999])

    assert found == {cancelled, stored}
    assert await document_jobs.ended_ids([]) == set()


async def test_the_store_claim_blocks_only_a_cancel_and_ends_with_the_job(queue: None) -> None:
    job = await _read_job("1")
    with pytest.raises(document_jobs.JobMovedError):  # a job that is not approved is not claimed
        await document_jobs.claim_for_store(job)
    await _approve(job)

    await document_jobs.claim_for_store(job)
    await document_jobs.claim_for_store(job)  # claiming twice is no error
    with pytest.raises(document_jobs.JobStoringError):
        await document_jobs.finish(job, JobState.CANCELLED)
    await document_jobs.release_store_claims(job)
    await document_jobs.claim_for_store(job)
    await document_jobs.release_store_claims()  # every claim, as at a start
    await document_jobs.claim_for_store(job)
    await document_jobs.finish(job, JobState.STORED)  # the server's own end is never refused

    cursor = await db.get_conn().execute("SELECT storing FROM document_jobs WHERE id = ?", (job,))
    assert tuple(await cursor.fetchone() or ()) == (0,)
    await cursor.close()


# --- a job that moved under its caller, and a finish that leaves the checkpoint (fix round) -------


async def test_a_job_that_is_no_longer_where_the_caller_saw_it_raises_the_moved_error(
    queue: None,
) -> None:
    """The moved error is a ValueError, narrow enough for a caller to tell a lost race from a bug."""
    job_id = await _read_job()
    await document_jobs.finish(job_id, JobState.CANCELLED)

    with pytest.raises(document_jobs.JobMovedError):
        await document_jobs.stage_unit(job_id, 1, _CANARY_TEXT, None)
    with pytest.raises(document_jobs.JobMovedError):
        await document_jobs.advance(job_id, JobState.READ)
    with pytest.raises(document_jobs.JobMovedError):
        await document_jobs.finish(job_id, JobState.CANCELLED)
    with pytest.raises(document_jobs.JobMovedError):
        async with db.transaction() as conn:
            await document_jobs.approve(conn, job_id, JobApproval(title="x", level="normal"))
    with pytest.raises(document_jobs.JobMovedError):
        await document_jobs.advance(job_id + 100, JobState.READ)
    assert issubclass(document_jobs.JobMovedError, ValueError)


async def test_a_bad_argument_is_a_plain_value_error_not_a_moved_job(queue: None) -> None:
    job_id = await _read_job()

    calls = (
        lambda: document_jobs.finish(job_id, JobState.READ),
        lambda: document_jobs.finish(job_id, JobState.REFUSED),
        lambda: document_jobs.stage_unit(job_id, -1, _CANARY_TEXT, None),
    )
    for call in calls:
        with pytest.raises(ValueError) as raised:  # noqa: PT011 - the type is the point
            await call()
        assert not isinstance(raised.value, document_jobs.JobMovedError)


async def test_finish_can_leave_the_checkpoint_to_the_server(
    queue: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-M3: the owner's tool erases inside its transaction and does not checkpoint in its process."""
    calls: list[str] = []

    async def until_done() -> bool:
        calls.append("until_done")
        return True

    monkeypatch.setattr(db, "checkpoint_wal_until_done", until_done)
    job_id = await _read_job()

    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)

    assert calls == []
    assert await _row(job_id, "state, file_name") == ("cancelled", None)
    assert await _unit_rows(job_id) == 0


async def test_latest_ended_at_is_the_newest_stamp_of_a_job_that_ended(queue: None) -> None:
    assert await document_jobs.latest_ended_at() is None
    live = await _read_job("1")
    assert await document_jobs.latest_ended_at() is None  # a live job is not an end
    await document_jobs.finish(live, JobState.CANCELLED, checkpoint=False)
    first = await document_jobs.latest_ended_at()
    assert first is not None
    other = await _insert(_new("2"))
    await document_jobs.finish(other, JobState.REFUSED, reason=document_gate.UNREADABLE)

    second = await document_jobs.latest_ended_at()

    assert second is not None
    assert second >= first
