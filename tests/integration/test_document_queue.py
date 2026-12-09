"""The document queue's worker: lanes, window, batches and preemption (Plan 0093 Task 5).

The database is a real temporary one, the documents folder a temporary folder, the idle gate a
fresh armed one driven with explicit times, and the child a fake ``read_range`` that stages the
units a scripted document holds. One test drives the real reader on the tracked canary PDF. Every
name and text is an invented canary.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
from io import BytesIO
from itertools import count as counter
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from PIL import Image
import pytest
from server.idle_gate import IdleGate
from server.memory import (
    document_gate,
    document_jobs,
    document_queue,
    document_sections,
)
from server.memory.document_jobs import DocumentJob, JobState, Lane, NewJob
from server.memory.document_range import RangeOutcome
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from server.memory.document_gate import DocumentFileFormat, FormatRule
    from server.memory.document_range import UnitSink

pytestmark = pytest.mark.integration

_QUIET = timedelta(seconds=120)
_START = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
# Santiago is UTC-3 in December: 09:00 local, outside the default 01:00-06:00 window ...
_DAY = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
# ... and 02:00 local, inside it.
_NIGHT = datetime(2026, 12, 10, 5, 0, tzinfo=UTC)
_FIXTURES = Path(__file__).parents[1] / "fixtures" / "documents"
_CANARY_NAME = "informe-canario.txt"
_CANARY_TEXT = "epicrisis canaria, texto de la pagina"
_BATCH = 3
_EVENT = "document.job"
_CLOSED_FIELDS = frozenset(
    {
        "event",
        "job_id",
        "state",
        "lane",
        "units_done",
        "units_total",
        "outcome",
        "reason",
        "error",
        "duration_ms",
    }
)
_serial = counter(1)
# What a canary file of each kind begins with, so the gate that runs again before a read passes it.
_DEFAULT_DATA = {".pdf": b"%%PDF-1.4 %s"}


@dataclass(frozen=True)
class _World:
    """What a test needs: the documents folder, the gate and the intake's stand-in."""

    root: Path
    gate: IdleGate
    intake: AsyncMock


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    """A temporary database, an armed gate, plenty of memory and a worker with no memory of its own."""
    root = tmp_path / "documents"
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "queue.db")
    monkeypatch.setattr(settings, "documents_dir", root)
    monkeypatch.setattr(settings, "household_timezone", "America/Santiago")
    monkeypatch.setattr(settings, "document_queue_window", "01:00-06:00")
    monkeypatch.setattr(settings, "document_queue_batch_pages", _BATCH)
    monkeypatch.setattr(settings, "document_queue_pause_s", 5.0)
    monkeypatch.setattr(settings, "document_queue_poll_s", 10.0)
    monkeypatch.setattr(settings, "document_queue_min_free_mb", 500)
    (root / "queue").mkdir(parents=True)
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    gate = IdleGate(_QUIET)
    gate.started(_START)
    intake = AsyncMock(return_value=None)
    monkeypatch.setattr(document_queue, "idle_gate", gate)
    monkeypatch.setattr(document_queue, "intake_once", intake)
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: 8000)
    monkeypatch.setattr(document_queue, "_state", document_queue._State())
    try:
        yield _World(root=root, gate=gate, intake=intake)
    finally:
        await document_queue.stop_queue()
        await db.close_db()
        db._conn = None


@dataclass
class _Fake:
    """A stand-in for ``read_range``: a document of scripted units, and what goes wrong with it."""

    texts: list[str]
    ocr_at: frozenset[int] = frozenset()
    fail_at: int | None = None
    refuse: str | None = None
    explode: bool = False
    stall_after: int | None = None
    ignore_first: bool = False
    started: asyncio.Event = field(default_factory=asyncio.Event)
    calls: list[tuple[int, int]] = field(default_factory=list)
    paths: list[Path] = field(default_factory=list)
    saw_cancel: bool = False

    async def __call__(
        self,
        path: Path,
        _rule: FormatRule,
        first: int,
        batch: int,
        *,
        on_unit: UnitSink,
        cancel: asyncio.Event,
    ) -> RangeOutcome:
        self.calls.append((first, batch))
        self.paths.append(path)
        if self.explode:
            raise RuntimeError("fallo canario")
        if self.refuse is not None:
            return RangeOutcome(refusal=self.refuse)
        total, read, ocr = len(self.texts), 0, 0
        start = 0 if self.ignore_first else first
        for index in range(start, min(start + batch, total)):
            if index == self.fail_at:
                return RangeOutcome(
                    total, read, ocr, failed_unit=index, refusal=document_gate.TOO_SLOW
                )
            if self.stall_after is not None and read == self.stall_after:
                self.started.set()
                await cancel.wait()
                self.saw_cancel = True
                return RangeOutcome(total, read, ocr, cancelled=True)
            await on_unit(index, self.texts[index], None)
            read += 1
            ocr += index in self.ocr_at
        return RangeOutcome(total, read, ocr)


def _use(monkeypatch: pytest.MonkeyPatch, fake: _Fake) -> _Fake:
    monkeypatch.setattr(document_queue, "read_range", fake)
    return fake


def _pages(total: int) -> list[str]:
    """One distinct line per page (letters, not numbers: the cleaning drops a repeated line)."""
    return [f"pagina canaria {chr(97 + i // 26)}{chr(97 + i % 26)}." for i in range(total)]


async def _queue_job(
    world: _World,
    *,
    suffix: str = ".txt",
    stored: DocumentFileFormat = "txt",
    lane: Lane = Lane.LIGHT,
    data: bytes | None = None,
) -> int:
    """A queued job whose original waits in ``queue/<id>/`` as the intake leaves it."""
    if data is None:
        data = _DEFAULT_DATA.get(suffix, b"%s") % f"{_CANARY_TEXT} {next(_serial)}".encode()
    new = NewJob(
        file_sha256=hashlib.sha256(data).hexdigest(),
        file_name=_CANARY_NAME,
        format=stored,
        lane=lane,
        suggested_level="normal",
        units_total=0,
    )
    async with db.transaction() as conn:
        job_id = await document_jobs.insert_job(conn, new)
    folder = world.root / "queue" / str(job_id)
    folder.mkdir()
    (folder / f"original{suffix}").write_bytes(data)
    return job_id


def _original(world: _World, job_id: int, suffix: str = ".txt") -> Path:
    return world.root / "queue" / str(job_id) / f"original{suffix}"


async def _job(job_id: int) -> DocumentJob:
    live = [job for job in await document_jobs.live_jobs() if job.id == job_id]
    assert len(live) == 1
    return live[0]


async def _row(job_id: int) -> tuple[object, ...]:
    cursor = await db.get_conn().execute(
        "SELECT state, lane, units_done, units_total, unit_failures, refusal_reason, file_name "
        "FROM document_jobs WHERE id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return tuple(row)


async def _state(job_id: int) -> str:
    return str((await _row(job_id))[0])


async def _unit_texts(job_id: int) -> list[tuple[int, str, float | None]]:
    return [
        (unit.unit_index, unit.text, unit.ocr_confidence)
        for unit in await document_jobs.staged_units(job_id)
    ]


async def _tick(now: datetime, times: int = 1) -> None:
    for _ in range(times):
        await document_queue.run_tick(now)


def _job_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The worker's own ``document.job`` lines (the repository logs the state changes)."""
    return [
        record
        for record in caplog.records
        if record.name == "server.memory.document_queue"
        and getattr(record, "event", None) == _EVENT
    ]


def _outcomes(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [getattr(record, "outcome", None) for record in _job_logs(caplog)]


def _png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (4, 4), "white").save(buffer, "PNG")
    return buffer.getvalue()


# --- a light job reads whenever the gate is idle ----------------------------------------------


async def test_a_light_job_is_read_in_batches_until_all_its_units_are_staged(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(7)))
    job_id = await _queue_job(world)

    await _tick(_DAY)
    assert (await _row(job_id))[:4] == ("reading", "light", 3, 7)
    await _tick(_DAY, 2)

    assert fake.calls == [(0, 3), (3, 3), (6, 3)]
    assert (await _row(job_id))[:4] == ("read", "light", 7, 7)
    assert [text for _index, text, _confidence in await _unit_texts(job_id)] == _pages(7)
    assert fake.paths == [_original(world, job_id)] * 3


async def test_the_intake_runs_every_idle_tick_before_the_batch(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(2)))
    await _queue_job(world)

    await _tick(_DAY)

    world.intake.assert_awaited_once_with(_DAY)


async def test_one_tick_runs_one_batch_of_one_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(9)))
    first = await _queue_job(world)
    second = await _queue_job(world)

    await _tick(_DAY)

    assert len(fake.calls) == 1
    assert await _state(first) == "reading"
    assert await _state(second) == "queued"  # not even claimed


async def test_the_oldest_job_is_read_to_the_end_before_the_next_one_starts(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(4)))
    first = await _queue_job(world)
    second = await _queue_job(world)

    await _tick(_DAY, 2)

    assert (await _state(first), await _state(second)) == ("read", "queued")
    await _tick(_DAY, 2)
    assert await _state(second) == "read"


# --- when it does not read ---------------------------------------------------------------------


async def test_a_request_in_flight_stops_the_tick_before_the_intake_and_the_claim(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    world.gate.request_started()

    await _tick(_DAY)

    assert fake.calls == []
    world.intake.assert_not_awaited()
    assert await _state(job_id) == "queued"


async def test_the_quiet_period_after_a_turn_keeps_the_worker_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    world.gate.request_started()
    world.gate.request_finished()
    world.gate.turn_ended(_DAY)

    await _tick(_DAY + _QUIET - timedelta(seconds=1))
    assert fake.calls == []
    await _tick(_DAY + _QUIET)

    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"


async def test_an_open_conversation_keeps_the_worker_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    monkeypatch.setattr(document_queue, "has_open_record", AsyncMock(return_value=True))

    await _tick(_DAY)

    assert fake.calls == []
    world.intake.assert_not_awaited()
    assert await _state(job_id) == "queued"


async def test_a_request_during_the_originals_check_skips_the_batch(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check hashes a big file off the loop; a turn that starts meanwhile wins."""
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    real = document_queue.files.sha256_of
    loop = asyncio.get_running_loop()

    def hashing(path: Path) -> str:
        # Run in a thread: the loop is told, and sees the request before the tick resumes.
        loop.call_soon_threadsafe(world.gate.request_started)
        return real(path)

    monkeypatch.setattr(document_queue.files, "sha256_of", hashing)

    await _tick(_DAY)

    assert fake.calls == []
    assert await _state(job_id) == "reading"  # claimed, not refused, and read later


async def test_one_batch_waits_the_pause_and_an_empty_tick_the_poll(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(6)))
    job_id = await _queue_job(world)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await document_queue._loop(clock=lambda: _DAY, sleep=sleep)

    assert waits == [5.0, 5.0, 10.0]  # two batches, then nothing to do
    assert await _state(job_id) == "read"


@pytest.mark.parametrize("free, starts", [(499, False), (500, True), (None, False)])
async def test_a_batch_starts_only_at_or_above_the_free_memory_floor(
    world: _World, monkeypatch: pytest.MonkeyPatch, free: int | None, starts: bool
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: free)

    await _tick(_DAY)

    assert bool(fake.calls) is starts
    assert await _state(job_id) == ("read" if starts else "queued")  # not claimed without room


async def test_unknown_free_memory_is_logged_once_not_every_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    _use(monkeypatch, _Fake(_pages(3)))
    await _queue_job(world)
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: None)

    await _tick(_DAY, 3)

    assert _outcomes(caplog).count("memory_unknown") == 1


# --- the two lanes -----------------------------------------------------------------------------


async def test_a_heavy_job_waits_for_the_window(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)

    await _tick(_DAY)
    assert fake.calls == []
    assert await _state(job_id) == "queued"
    await _tick(_NIGHT)

    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"


async def test_a_heavy_job_marked_now_is_read_outside_the_window(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(6)))
    waiting = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)
    marked = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)
    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, marked)

    await _tick(_DAY, 2)

    assert (await _state(waiting), await _state(marked)) == ("queued", "read")
    assert len(fake.calls) == 2


async def test_a_heavy_job_left_reading_when_the_window_closes_is_not_resumed_by_day(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(6)))
    heavy = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)
    light = await _queue_job(world)
    await _tick(_NIGHT)  # heavy: its first batch inside the window
    assert (await _row(heavy))[:3] == ("reading", "heavy", 3)

    await _tick(_DAY, 3)  # the window is closed: only the light job moves

    assert (await _row(heavy))[:3] == ("reading", "heavy", 3)
    assert await _state(light) == "read"
    assert fake.calls == [(0, 3), (0, 3), (3, 3)]


async def test_a_light_job_that_needed_the_ocr_moves_to_the_heavy_lane_and_stops(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(8), ocr_at=frozenset({1, 2})))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(_DAY)
    assert (await _row(job_id))[:3] == ("reading", "heavy", 3)
    await _tick(_DAY, 2)  # by day nothing more happens to it
    assert len(fake.calls) == 1
    await _tick(_NIGHT, 2)  # the window finishes it

    assert fake.calls[1:] == [(3, 3), (6, 3)]
    assert await _state(job_id) == "read"


async def test_a_photograph_read_by_the_ocr_in_one_batch_is_simply_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(["texto de la foto canaria"], ocr_at=frozenset({0})))
    job_id = await _queue_job(world, suffix=".png", stored="image", data=_png())

    await _tick(_DAY)

    assert (await _row(job_id))[:3] == ("read", "light", 1)


@pytest.mark.parametrize("suffix, stored", [(".wav", "audio"), (".mp4", "video")])
async def test_a_recording_stays_queued_for_task_six(
    world: _World, monkeypatch: pytest.MonkeyPatch, suffix: str, stored: DocumentFileFormat
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    recording = await _queue_job(world, suffix=suffix, stored=stored, lane=Lane.HEAVY)
    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, recording)  # even marked, even at night
    text = await _queue_job(world)

    await _tick(_NIGHT, 2)

    assert await _state(recording) == "queued"
    assert await _state(text) == "read"  # the recording does not block the jobs behind it
    assert all(path != _original(world, recording, suffix) for path in fake.paths)


# --- preemption --------------------------------------------------------------------------------


async def test_a_request_mid_batch_kills_the_child_and_the_units_are_read_again_later(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _pages(9)
    stalled = _use(monkeypatch, _Fake(texts, stall_after=2))
    job_id = await _queue_job(world)

    tick = asyncio.create_task(document_queue.run_tick(_DAY))
    await asyncio.wait_for(stalled.started.wait(), timeout=5)
    world.gate.request_started()  # a voice turn arrives
    await asyncio.wait_for(tick, timeout=5)
    world.gate.request_finished()
    world.gate.turn_ended(_DAY)

    assert stalled.saw_cancel
    assert (await _row(job_id))[:3] == ("reading", "light", 2)  # the two staged units stay
    resumed = _use(monkeypatch, _Fake(texts))
    await _tick(_DAY + _QUIET, 3)
    assert resumed.calls[0] == (2, _BATCH)  # read again from where it stopped
    assert await _state(job_id) == "read"
    assert [text for _index, text, _confidence in await _unit_texts(job_id)] == texts


async def test_a_job_killed_at_a_unit_and_resumed_after_a_restart_has_the_same_units(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 10)
    texts = _pages(25)
    _use(monkeypatch, _Fake(texts))
    uninterrupted = await _queue_job(world)
    await _tick(_DAY, 3)
    assert await _state(uninterrupted) == "read"
    expected = await _unit_texts(uninterrupted)

    stalled = _use(monkeypatch, _Fake(texts, stall_after=4))
    killed = await _queue_job(world)
    tick = asyncio.create_task(document_queue.run_tick(_DAY))
    await asyncio.wait_for(stalled.started.wait(), timeout=5)
    world.gate.request_started()
    await asyncio.wait_for(tick, timeout=5)
    world.gate.request_finished()
    assert (await _row(killed))[2] == 4
    monkeypatch.setattr(document_queue, "_state", document_queue._State())  # a new process
    _use(monkeypatch, _Fake(texts))
    await _tick(_DAY, 3)

    assert await _state(killed) == "read"
    assert await _unit_texts(killed) == expected


async def test_a_batch_run_twice_leaves_no_duplicate_unit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rerun = _use(monkeypatch, _Fake(_pages(6), ignore_first=True))
    job_id = await _queue_job(world)

    await _tick(_DAY, 2)  # the second batch reads units 0 to 2 again

    assert [index for index, _text, _confidence in await _unit_texts(job_id)] == [0, 1, 2]
    assert (await _row(job_id))[:3] == ("reading", "light", 3)  # not advanced as if six were read
    assert rerun.calls == [(0, 3), (3, 3)]


# --- what a batch's outcome does to a job ------------------------------------------------------


async def test_a_unit_that_fails_three_times_refuses_the_job_and_deletes_its_file(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(6), fail_at=4))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(_DAY, 2)  # unit 3 staged, then unit 4 fails: one strike
    assert (await _row(job_id))[:5] == ("reading", "light", 4, 6, 1)
    await _tick(_DAY)
    assert (await _row(job_id))[4] == 2
    assert (await _state(job_id)) == "reading"
    await _tick(_DAY)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("refused", document_jobs.UNREADABLE_PAGES, None)
    assert not (world.root / "queue" / str(job_id)).exists()
    assert await _unit_texts(job_id) == []


@dataclass
class _Flaky(_Fake):
    """A document whose units each fail once, at the first batch that asks for them."""

    once: set[int] = field(default_factory=set)

    async def __call__(
        self,
        path: Path,
        rule: FormatRule,
        first: int,
        batch: int,
        *,
        on_unit: UnitSink,
        cancel: asyncio.Event,
    ) -> RangeOutcome:
        if first in self.once:
            self.once.discard(first)
            self.calls.append((first, batch))
            return RangeOutcome(
                len(self.texts), 0, 0, failed_unit=first, refusal=document_gate.TOO_SLOW
            )
        return await super().__call__(path, rule, first, batch, on_unit=on_unit, cancel=cancel)


async def test_three_pages_that_each_fail_once_do_not_refuse_the_document(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 1)
    _use(monkeypatch, _Flaky(_pages(9), once={1, 4, 7}))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(_DAY, 12)

    row = await _row(job_id)
    assert (row[0], row[2]) == ("read", 9)
    assert len(await _unit_texts(job_id)) == 9
    assert (world.root / "queue" / str(job_id)).exists()  # the file was never deleted


async def test_a_strike_is_cleared_when_the_job_moves_past_the_unit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 1)
    _use(monkeypatch, _Flaky(_pages(9), once={1}))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")
    await _tick(_DAY, 2)  # unit 0 read, unit 1 fails once
    assert (await _row(job_id))[4] == 1

    await _tick(_DAY)  # unit 1 reads

    assert (await _row(job_id))[2:5] == (2, 9, 0)


async def test_a_failure_after_progress_counts_as_the_first_at_the_new_unit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = _use(monkeypatch, _Fake(_pages(9), fail_at=4))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")
    await _tick(_DAY, 3)  # units 0-2, then 3 staged and 4 fails (1), then 4 fails again (2)
    assert (await _row(job_id))[4] == 2

    flaky.fail_at = 5  # the job reads unit 4 and then fails at 5: progress, then a failure
    await _tick(_DAY)

    row = await _row(job_id)
    assert (row[0], row[2], row[4]) == ("reading", 5, 1)


@dataclass
class _StageThenCrash(_Fake):
    """A document whose batch stages its units and then the process dies before anything else."""

    async def __call__(
        self,
        path: Path,
        rule: FormatRule,
        first: int,
        batch: int,
        *,
        on_unit: UnitSink,
        cancel: asyncio.Event,
    ) -> RangeOutcome:
        await super().__call__(path, rule, first, batch, on_unit=on_unit, cancel=cancel)
        raise RuntimeError("el proceso murio aqui")


async def test_strikes_never_outlive_progress_even_if_the_process_dies_after_staging(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(9), fail_at=2))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")
    await _tick(_DAY, 2)  # units 0 and 1 staged and a strike at unit 2, then a second one
    assert (await _row(job_id))[2:5] == (2, 0, 2)

    crashing = _StageThenCrash(_pages(9))  # units 2-4 are staged, then the process dies
    monkeypatch.setattr(document_queue, "read_range", crashing)
    await _tick(_DAY)
    monkeypatch.setattr(document_queue, "_state", document_queue._State())  # a new process
    assert (await _row(job_id))[2:5] == (5, 0, 0)

    fake.fail_at = 5  # one failure at the next unit, ever
    monkeypatch.setattr(document_queue, "read_range", fake)
    await _tick(_DAY)

    row = await _row(job_id)
    assert (row[0], row[2], row[4]) == ("reading", 5, 1)  # one strike does not refuse the job


async def test_a_machine_that_cannot_start_the_child_never_refuses_the_job_or_deletes_the_file(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")

    async def no_room(*_args: object, **_kwargs: object) -> None:
        raise OSError(1455, "paging file too small")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_room)
    data = (_FIXTURES / "guia-cuidados-rodilla.pdf").read_bytes()
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", data=data)

    await _tick(_DAY, 2)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("reading", None, _CANARY_NAME)
    assert (world.root / "queue" / str(job_id)).exists()
    assert _outcomes(caplog).count("error") == 2
    assert {getattr(r, "error", None) for r in _job_logs(caplog)} == {"ChildUnavailableError"}


async def test_a_refusal_ends_the_job_with_that_reason_and_deletes_its_file(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([], refuse=document_gate.NO_TEXT))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(_DAY)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("refused", document_gate.NO_TEXT, None)
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_a_refusal_outside_the_closed_reasons_is_shown_as_unreadable(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([], refuse="un motivo que nadie definio"))
    job_id = await _queue_job(world)

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_gate.UNREADABLE


async def test_a_document_that_projects_over_its_section_cap_is_refused_after_a_few_batches(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 15)
    monkeypatch.setattr(document_sections, "MAX_PDF_SECTIONS", 35)
    fake = _use(monkeypatch, _Fake(_pages(40)))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(_DAY)  # 15 units: nothing is projected before 30
    assert await _state(job_id) == "reading"
    await _tick(_DAY)  # 30 sections in 30 units of 40: 40 sections over a cap of 35

    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_sections.TOO_LONG)
    assert fake.calls == [(0, 15), (15, 15)]  # not read to the 40th page
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_the_count_the_child_made_is_recorded_on_the_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(7)))
    job_id = await _queue_job(world)

    await _tick(_DAY)

    assert (await _job(job_id)).units_total == 7


# --- the original, before the child opens it ---------------------------------------------------


async def test_a_job_whose_original_is_missing_is_refused_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    _original(world, job_id).unlink()

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_MISSING
    assert fake.calls == []
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_a_job_whose_folder_is_missing_is_refused_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    _original(world, job_id).unlink()
    (world.root / "queue" / str(job_id)).rmdir()

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_MISSING
    assert fake.calls == []


async def test_an_original_with_another_hash_is_refused_and_its_folder_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    _original(world, job_id).write_bytes(b"otro contenido canario")

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_CHANGED
    assert fake.calls == []
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_an_original_with_a_second_name_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    os.link(_original(world, job_id), world.root / "alias-canario.txt")  # a hard link

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_CHANGED
    assert fake.calls == []


async def test_an_original_that_is_a_link_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    data = b"contenido canario del enlace"
    job_id = await _queue_job(world, data=data)
    target = world.root / "destino-canario.txt"
    target.write_bytes(data)
    original = _original(world, job_id)
    original.unlink()
    try:
        original.symlink_to(target)
    except OSError:
        pytest.skip("this machine may not make symbolic links")

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_CHANGED
    assert fake.calls == []
    assert target.read_bytes() == data  # what the link pointed at is untouched


async def test_an_original_the_gate_refuses_now_is_refused_with_the_gates_reason(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    data = b"este PDF falso no empieza con la firma de un PDF"
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", data=data)

    await _tick(_DAY)

    assert (await _row(job_id))[5] == document_gate.NOT_WHAT_IT_SAYS
    assert fake.calls == []


async def test_the_original_is_hashed_once_per_job_and_looked_at_again_every_batch(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(9)))
    job_id = await _queue_job(world)
    hashed: list[Path] = []
    real = document_queue.files.sha256_of

    def counting(path: Path) -> str:
        hashed.append(path)
        return real(path)

    monkeypatch.setattr(document_queue.files, "sha256_of", counting)

    await _tick(_DAY, 2)
    assert len(hashed) == 1  # two batches, one hash
    original = _original(world, job_id)
    stat = original.stat()
    os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    await _tick(_DAY)  # the entry changed: it is checked in full again

    assert len(hashed) == 2
    assert await _state(job_id) == "read"


# --- things that go wrong inside the worker ----------------------------------------------------


async def test_an_error_in_the_intake_is_logged_by_type_and_the_batch_still_runs(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    world.intake.side_effect = RuntimeError("fallo canario del intake")
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)

    await _tick(_DAY)

    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"
    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    assert "RuntimeError" in shown
    assert "fallo canario" not in shown


async def test_an_error_in_the_tick_never_escapes_and_the_next_tick_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    with monkeypatch.context() as broken:
        broken.setattr(document_queue, "has_open_record", AsyncMock(side_effect=OSError("disco")))
        await _tick(_DAY)  # does not raise

    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    assert "OSError" in shown
    assert "disco" not in shown
    assert await _state(job_id) == "queued"
    await _tick(_DAY)
    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"


async def test_a_job_is_never_refused_for_our_own_error_and_is_given_up_after_a_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    broken = _use(monkeypatch, _Fake(_pages(3), explode=True))
    bad = await _queue_job(world)
    good = await _queue_job(world)

    await _tick(_DAY, document_queue.MAX_RETRIES)
    assert await _state(bad) == "reading"  # never refused, never lost
    assert len(broken.calls) == document_queue.MAX_RETRIES
    broken.explode = False
    await _tick(_DAY, 2)  # this process no longer picks the broken one

    assert await _state(bad) == "reading"
    assert await _state(good) == "read"
    assert _outcomes(caplog).count("given_up") == 1


async def test_a_batch_that_works_clears_the_retries_of_its_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = _use(monkeypatch, _Fake(_pages(9), explode=True))
    job_id = await _queue_job(world)
    await _tick(_DAY, document_queue.MAX_RETRIES - 1)
    flaky.explode = False
    await _tick(_DAY)  # one good batch: the strikes are forgotten
    flaky.explode = True
    await _tick(_DAY, document_queue.MAX_RETRIES - 1)
    flaky.explode = False

    await _tick(_DAY, 2)

    assert await _state(job_id) == "read"


# --- the logs ----------------------------------------------------------------------------------


async def test_every_step_logs_closed_fields_and_never_a_name_a_text_or_a_path(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="server.memory.document_queue")
    _use(monkeypatch, _Fake(_pages(7), ocr_at=frozenset({5})))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")
    refused = await _queue_job(world)
    _original(world, refused).unlink()

    await _tick(_DAY, 2)  # the batches of the job; the missing original is refused later
    await _tick(_NIGHT, 4)

    records = _job_logs(caplog)
    assert set(_outcomes(caplog)) >= {"partial", "heavy", "read", "refused"}
    standard = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}
    for record in records:
        assert set(vars(record)) - standard <= _CLOSED_FIELDS
        assert getattr(record, "job_id") in {job_id, refused, None}  # noqa: B009 - a log field
        assert isinstance(getattr(record, "duration_ms"), int)  # noqa: B009 - a log field
    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    for secret in (_CANARY_NAME, _CANARY_TEXT, "pagina canaria", str(world.root), "original.pdf"):
        assert secret not in shown


# --- starting and stopping ---------------------------------------------------------------------


async def test_the_loop_starts_once_goes_on_ticking_and_stops(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = asyncio.Event()
    seen: list[datetime] = []

    async def tick(now: datetime) -> None:
        seen.append(now)
        ticks.set()

    monkeypatch.setattr(document_queue, "run_tick", tick)
    monkeypatch.setattr(settings, "document_queue_poll_s", 0.01)

    document_queue.start_queue()
    document_queue.start_queue()  # idempotent
    await asyncio.wait_for(ticks.wait(), timeout=5)
    await document_queue.stop_queue()
    await document_queue.stop_queue()  # idempotent
    after = len(seen)
    await asyncio.sleep(0.05)

    assert len(seen) == after  # no tick after the stop
    assert all(moment.tzinfo is not None for moment in seen)


# --- the real reader, end to end ---------------------------------------------------------------


async def test_a_canary_pdf_goes_from_queued_to_read_through_the_real_reader(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 2)
    data = (_FIXTURES / "guia-cuidados-rodilla.pdf").read_bytes()
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", data=data)

    await _tick(_DAY, 2)

    assert (await _row(job_id))[:4] == ("read", "light", 3, 3)
    texts = [text for _index, text, _confidence in await _unit_texts(job_id)]
    assert len(texts) == 3
    assert "cada ocho horas" in texts[1]
    assert _original(world, job_id, ".pdf").read_bytes() == data  # the reading changed nothing


# --- the pieces the sender of a tick relies on -------------------------------------------------


async def test_a_read_job_is_not_picked_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(2)))
    job_id = await _queue_job(world)
    await _tick(_DAY)
    assert await _state(job_id) == "read"

    await _tick(_DAY, 3)

    assert len(fake.calls) == 1
    assert (await _job(job_id)).state is JobState.READ
