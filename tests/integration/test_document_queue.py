"""The document queue's worker: lanes, window, batches and preemption (Plan 0093 Task 5).

The database is a real temporary one, the documents folder a temporary folder, the idle gate a
fresh armed one driven with explicit times, and the child a fake ``read_range`` that stages the
units a scripted document holds. One test drives the real reader on the tracked canary PDF. Every
name and text is an invented canary.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import hashlib
from io import BytesIO
from itertools import count as counter
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
import wave
import zlib

import httpx
import numpy as np
from PIL import Image
import pytest
from server.idle_gate import IdleGate, InFlightMiddleware, heard_nothing
from server.logging_setup import JsonLinesFormatter
from server.memory import (
    document_gate,
    document_jobs,
    document_queue,
    document_sections,
)
from server.memory.document_gate import rule_for
from server.memory.document_jobs import DocumentJob, JobState, Lane, NewJob
from server.memory.document_range import RangeOutcome
from server.memory.document_range_media import read_recording_range
from server.settings import settings
from server.timestamps import instant_text

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from server.memory.document_gate import DocumentFileFormat, FormatRule
    from server.memory.document_range import UnitSink
    from server.memory.document_range_media import Transcribe
    from server.request_context import Receive, Scope, Send

pytestmark = [pytest.mark.integration, pytest.mark.process]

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
        "format",
        "level",
    }
)
_serial = counter(1)
# What a canary file of each kind begins with, so the gate that runs again before a read passes it.
_DEFAULT_DATA = {".pdf": b"%%PDF-1.4 %s"}


@dataclass
class _Hearer:
    """Stands in for ``stt.transcribe_recording_window``: a text that depends on the window's WAV."""

    wavs: list[bytes] = field(default_factory=list, repr=False)
    silent: bool = False
    on_window: Callable[[int], None] | None = None

    async def __call__(self, wav: bytes) -> str:
        position = len(self.wavs)
        self.wavs.append(wav)
        if self.on_window is not None:
            self.on_window(position)
        return "" if self.silent else _heard(wav)


def _heard(wav: bytes) -> str:
    return f"minuto canario {zlib.crc32(wav):08x}"


@dataclass(frozen=True)
class _World:
    """What a test needs: the documents folder, the gate and the intake's stand-in."""

    root: Path
    gate: IdleGate
    intake: AsyncMock
    transcribe: _Hearer
    http_client: httpx.AsyncClient


def _ollama_down(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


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
    # The lifespan's shared client, here one whose Ollama never answers (the cap alone applies).
    client = httpx.AsyncClient(transport=httpx.MockTransport(_ollama_down))
    try:
        yield _World(root=root, gate=gate, intake=intake, transcribe=_Hearer(), http_client=client)
    finally:
        await document_queue.stop_queue()
        await client.aclose()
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


async def _tick(world: _World, now: datetime, times: int = 1) -> None:
    for _ in range(times):
        await document_queue.run_tick(now, world.transcribe, world.http_client)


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

    await _tick(world, _DAY)
    assert (await _row(job_id))[:4] == ("reading", "light", 3, 7)
    await _tick(world, _DAY, 2)

    assert fake.calls == [(0, 3), (3, 3), (6, 3)]
    assert (await _row(job_id))[:4] == ("read", "light", 7, 7)
    assert [text for _index, text, _confidence in await _unit_texts(job_id)] == _pages(7)
    assert fake.paths == [_original(world, job_id)] * 3


async def test_the_intake_runs_every_idle_tick_before_the_batch(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(2)))
    await _queue_job(world)

    await _tick(world, _DAY)

    world.intake.assert_awaited_once_with(_DAY)


async def test_one_tick_runs_one_batch_of_one_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(9)))
    first = await _queue_job(world)
    second = await _queue_job(world)

    await _tick(world, _DAY)

    assert len(fake.calls) == 1
    assert await _state(first) == "reading"
    assert await _state(second) == "queued"  # not even claimed


async def test_the_oldest_job_is_read_to_the_end_before_the_next_one_starts(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(4)))
    first = await _queue_job(world)
    second = await _queue_job(world)

    await _tick(world, _DAY, 2)

    assert (await _state(first), await _state(second)) == ("read", "queued")
    await _tick(world, _DAY, 2)
    assert await _state(second) == "read"


# --- when it does not read ---------------------------------------------------------------------


async def test_a_request_in_flight_stops_the_tick_before_the_intake_and_the_claim(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    world.gate.request_started()

    await _tick(world, _DAY)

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

    await _tick(world, _DAY + _QUIET - timedelta(seconds=1))
    assert fake.calls == []
    await _tick(world, _DAY + _QUIET)

    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"


async def test_an_open_conversation_keeps_the_worker_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    monkeypatch.setattr(document_queue, "has_open_record", AsyncMock(return_value=True))

    await _tick(world, _DAY)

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

    await _tick(world, _DAY)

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
        await document_queue._loop(
            transcribe=world.transcribe,
            http_client=world.http_client,
            clock=lambda: _DAY,
            sleep=sleep,
        )

    assert waits == [5.0, 5.0, 10.0]  # two batches, then nothing to do
    assert await _state(job_id) == "read"


@pytest.mark.parametrize("free, starts", [(499, False), (500, True), (None, False)])
async def test_a_batch_starts_only_at_or_above_the_free_memory_floor(
    world: _World, monkeypatch: pytest.MonkeyPatch, free: int | None, starts: bool
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: free)

    await _tick(world, _DAY)

    assert bool(fake.calls) is starts
    assert await _state(job_id) == ("read" if starts else "queued")  # not claimed without room


async def test_unknown_free_memory_is_logged_once_not_every_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    _use(monkeypatch, _Fake(_pages(3)))
    await _queue_job(world)
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: None)

    await _tick(world, _DAY, 3)

    assert _outcomes(caplog).count("memory_unknown") == 1


# --- the two lanes -----------------------------------------------------------------------------


async def test_a_heavy_job_waits_for_the_window(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)

    await _tick(world, _DAY)
    assert fake.calls == []
    assert await _state(job_id) == "queued"
    await _tick(world, _NIGHT)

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

    await _tick(world, _DAY, 2)

    assert (await _state(waiting), await _state(marked)) == ("queued", "read")
    assert len(fake.calls) == 2


async def test_a_heavy_job_left_reading_when_the_window_closes_is_not_resumed_by_day(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(6)))
    heavy = await _queue_job(world, suffix=".pdf", stored="pdf", lane=Lane.HEAVY)
    light = await _queue_job(world)
    await _tick(world, _NIGHT)  # heavy: its first batch inside the window
    assert (await _row(heavy))[:3] == ("reading", "heavy", 3)

    await _tick(world, _DAY, 3)  # the window is closed: only the light job moves

    assert (await _row(heavy))[:3] == ("reading", "heavy", 3)
    assert await _state(light) == "read"
    assert fake.calls == [(0, 3), (0, 3), (3, 3)]


async def test_a_light_job_that_needed_the_ocr_moves_to_the_heavy_lane_and_stops(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(8), ocr_at=frozenset({1, 2})))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(world, _DAY)
    assert (await _row(job_id))[:3] == ("reading", "heavy", 3)
    await _tick(world, _DAY, 2)  # by day nothing more happens to it
    assert len(fake.calls) == 1
    await _tick(world, _NIGHT, 2)  # the window finishes it

    assert fake.calls[1:] == [(3, 3), (6, 3)]
    assert await _state(job_id) == "read"


async def test_a_photograph_read_by_the_ocr_in_one_batch_is_simply_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(["texto de la foto canaria"], ocr_at=frozenset({0})))
    job_id = await _queue_job(world, suffix=".png", stored="image", data=_png())

    await _tick(world, _DAY)

    assert (await _row(job_id))[:3] == ("read", "light", 1)


# --- a recording, read by minute windows through the injected transcriber (Plan 0093 Task 6) ---
# The real reader and the real child decode a canary WAV; the transcriber is a fake. The server's
# own Whisper never loads here.

_RATE = 16_000


def _canary_wav(seconds: int, pitch: float = 441.37) -> bytes:
    """A 16 kHz mono int16 WAV of *seconds* of a tone whose phase differs in every window.

    The pitch gives a fractional number of cycles per minute, so no two windows are alike; a
    different *pitch* makes a different file (the queue refuses two live jobs of the same bytes).
    """
    count = _RATE * seconds
    tone = (np.sin(2 * np.pi * pitch * np.arange(count) / _RATE) * 8000).astype(np.int16)
    out = BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes(tone.tobytes())
    return out.getvalue()


async def _queue_recording(world: _World, seconds: int, pitch: float | None = None) -> int:
    """A queued voice note of *seconds* seconds, in the heavy lane as the intake leaves it.

    Each call without a *pitch* is a file of its own (a pitch from the test serial, whose step
    never reaches a whole number of cycles per minute).
    """
    data = _canary_wav(seconds, 441.375 + 0.11 * next(_serial) if pitch is None else pitch)
    return await _queue_job(world, suffix=".wav", stored="audio", lane=Lane.HEAVY, data=data)


async def _heard_whole(world: _World, job_id: int) -> list[tuple[int, str, float | None]]:
    """What one batch as long as the recording hears of the job's original (no queue, no stage)."""
    original = _original(world, job_id, ".wav")
    heard: list[tuple[int, str, float | None]] = []

    async def keep(index: int, text: str, confidence: float | None) -> None:
        heard.append((index, text, confidence))

    outcome = await read_recording_range(
        original,
        rule_for(original),
        0,
        20,
        transcribe=_Hearer(),
        on_unit=keep,
        cancel=asyncio.Event(),
        idle=lambda: True,
    )
    assert outcome.refusal is None
    return heard


def _minutes_per_batch(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_minutes", minutes)


async def test_a_recording_is_read_in_batches_of_minutes_through_the_injected_transcriber(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 2)
    job_id = await _queue_recording(world, 250)  # five windows, the last of ten seconds

    await _tick(world, _NIGHT)
    assert (await _row(job_id))[:4] == ("reading", "heavy", 2, 5)
    await _tick(world, _NIGHT, 2)

    assert (await _row(job_id))[:4] == ("read", "heavy", 5, 5)
    units = [text for _index, text, _confidence in await _unit_texts(job_id)]
    assert units == [_heard(wav) for wav in world.transcribe.wavs]
    assert len(units) == 5
    assert world.transcribe.wavs[0] != world.transcribe.wavs[1]  # each minute is its own audio


async def test_a_recording_read_in_batches_stages_what_one_batch_would(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 2)
    split = await _queue_recording(world, 250)
    await _tick(world, _NIGHT, 3)

    assert await _state(split) == "read"
    assert await _unit_texts(split) == await _heard_whole(world, split)


async def test_a_recording_that_ends_on_a_batch_boundary_needs_one_empty_batch_to_finish(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 2)
    job_id = await _queue_recording(world, 120)  # exactly two windows

    await _tick(world, _NIGHT)
    # The declared length is right, so the total says it from the first batch; but the batch was
    # full, so the end is not proven and the job is not finished on it.
    assert (await _row(job_id))[:4] == ("reading", "heavy", 2, 2)
    await _tick(world, _NIGHT)

    assert (await _row(job_id))[:4] == ("read", "heavy", 2, 2)  # the total never moved
    assert len(world.transcribe.wavs) == 2  # the empty batch heard nothing


async def test_a_recording_is_always_in_the_heavy_lane_so_it_waits_for_the_window(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    waiting = await _queue_recording(world, 70)
    marked = await _queue_recording(world, 70)
    async with db.transaction() as conn:
        await document_jobs.mark_now(conn, marked)

    await _tick(world, _DAY, 2)  # by day only the job marked «now» moves

    assert (await _state(waiting), await _state(marked)) == ("queued", "read")
    await _tick(world, _NIGHT)
    assert await _state(waiting) == "read"


async def test_a_minute_with_no_speech_is_staged_empty_and_the_job_is_still_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    world.transcribe.on_window = lambda position: setattr(world.transcribe, "silent", position == 1)
    job_id = await _queue_recording(world, 130)

    await _tick(world, _NIGHT)

    assert (await _row(job_id))[:4] == ("read", "heavy", 3, 3)
    assert [bool(text) for _index, text, _confidence in await _unit_texts(job_id)] == [
        True,
        False,
        True,
    ]


async def test_a_recording_in_which_nothing_was_heard_is_refused_as_no_speech(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    world.transcribe.silent = True
    job_id = await _queue_recording(world, 130)

    await _tick(world, _NIGHT)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("refused", document_gate.NO_SPEECH, None)
    assert not (world.root / "queue" / str(job_id)).exists()  # its file is deleted
    assert await _unit_texts(job_id) == []


async def test_a_turn_during_a_window_drops_it_and_the_minute_is_heard_again_later(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    job_id = await _queue_recording(world, 130)
    expected = await _heard_whole(world, job_id)
    world.transcribe.wavs.clear()
    world.transcribe.on_window = lambda position: (
        world.gate.request_started() if position == 1 else None
    )
    await _tick(world, _NIGHT)  # a voice turn arrives while minute 1 is being heard
    world.transcribe.on_window = None
    world.gate.request_finished()
    world.gate.turn_ended(_NIGHT)

    assert (await _row(job_id))[:3] == (
        "reading",
        "heavy",
        1,
    )  # minute 0 stays, minute 1 is dropped
    await _tick(world, _NIGHT + _QUIET, 2)

    assert await _state(job_id) == "read"
    assert await _unit_texts(job_id) == expected


async def test_no_window_is_started_while_the_gate_is_busy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    job_id = await _queue_recording(world, 130)
    world.gate.request_started()

    await _tick(world, _NIGHT)

    assert world.transcribe.wavs == []
    assert await _state(job_id) == "queued"


async def test_a_batch_of_a_recording_has_the_minutes_setting_and_a_text_the_pages_setting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _minutes_per_batch(monkeypatch, 4)
    recorded: list[tuple[str, int, int]] = []

    async def fake_recording(
        _path: Path,
        rule: FormatRule,
        first: int,
        count: int,
        *,
        on_unit: UnitSink,
        **_kwargs: object,
    ) -> RangeOutcome:
        recorded.append((rule.stored, first, count))
        await on_unit(0, "minuto canario", None)
        return RangeOutcome(units_total=1, units_read=1)  # the whole recording in one minute

    monkeypatch.setattr(document_queue, "read_recording_range", fake_recording)
    fake = _use(monkeypatch, _Fake(_pages(2)))
    await _queue_recording(world, 70)
    await _queue_job(world)

    await _tick(world, _NIGHT, 2)

    assert set(recorded) == {("audio", 0, 4)}
    assert fake.calls == [(0, _BATCH)]


async def test_a_recording_goes_through_the_originals_check_and_is_refused_when_it_is_gone(
    world: _World,
) -> None:
    job_id = await _queue_recording(world, 70)
    _original(world, job_id, ".wav").unlink()

    await _tick(world, _NIGHT)

    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_jobs.ORIGINAL_MISSING)
    assert world.transcribe.wavs == []


async def test_a_minute_that_fails_three_times_refuses_the_recording(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(*_args: object, **_kwargs: object) -> RangeOutcome:
        return RangeOutcome(failed_unit=0, refusal=document_gate.TOO_SLOW)

    monkeypatch.setattr(document_queue, "read_recording_range", failing)
    job_id = await _queue_recording(world, 70)

    await _tick(world, _NIGHT, 3)

    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_gate.UNREADABLE)
    assert "página" not in str(row[5])  # a recording has minutes, not pages


async def test_a_failure_of_the_transcriber_leaves_the_recording_reading_for_a_retry(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _minutes_per_batch(monkeypatch, 5)
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")

    def explode(position: int) -> None:
        if position == 1:
            raise RuntimeError("fallo canario")

    world.transcribe.on_window = explode
    job_id = await _queue_recording(world, 130)

    await _tick(world, _NIGHT)

    assert (await _row(job_id))[:3] == ("reading", "heavy", 1)  # minute 0 staged, the job lives
    assert "error" in _outcomes(caplog)
    world.transcribe.on_window = None
    await _tick(world, _NIGHT)
    assert await _state(job_id) == "read"


async def test_a_recording_logs_closed_fields_and_never_a_text_or_a_path(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="server.memory.document_queue")
    _minutes_per_batch(monkeypatch, 2)
    job_id = await _queue_recording(world, 130)

    await _tick(world, _NIGHT, 2)

    standard = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}
    records = _job_logs(caplog)
    assert {"partial", "read"} <= set(_outcomes(caplog))
    for record in records:
        assert set(vars(record)) - standard <= _CLOSED_FIELDS
        assert getattr(record, "job_id") == job_id  # noqa: B009 - a log field
    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    for secret in (_CANARY_NAME, "minuto canario", str(world.root), "original.wav"):
        assert secret not in shown


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in _job_logs(caplog)]


async def test_the_line_of_a_read_job_says_which_job_and_never_its_name(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Plan 0095, F-3: number, format, lane, level and units on the console line."""
    caplog.set_level(logging.DEBUG, logger="server.memory.document_queue")
    _use(monkeypatch, _Fake(_pages(4)))
    job_id = await _queue_job(world)

    await _tick(world, _DAY, 2)

    assert _messages(caplog) == [
        f"Document queue: partial (job {job_id}, txt, light, normal, 3/4)",
        f"Document queue: read (job {job_id}, txt, light, normal, 4/4)",
    ]
    assert _CANARY_NAME not in caplog.text


async def test_the_line_of_a_job_with_no_units_yet_leaves_them_out(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use(monkeypatch, _Fake([], refuse=document_gate.TOO_SLOW))
    job_id = await _queue_job(world)

    await _tick(world, _DAY)

    assert _messages(caplog) == [f"Document queue: refused (job {job_id}, txt, light, normal)"]


async def test_the_line_says_the_owners_level_once_there_is_one(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="server.memory.document_queue")
    await _queue_job(world)
    [queued] = await document_jobs.live_jobs()
    titled = replace(queued, level="sensitive", title="titulo canario")

    document_queue._log_step(titled, document_queue._Step(document_queue._Outcome.STORED))

    assert _messages(caplog) == [f"Document queue: stored (job {titled.id}, txt, light, sensitive)"]
    assert "titulo canario" not in " ".join(repr(vars(record)) for record in _job_logs(caplog))


def test_the_line_of_a_step_with_only_a_number_and_of_one_with_no_job(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="server.memory.document_queue")
    outcome = document_queue._Outcome

    document_queue._log_step(None, document_queue._Step(outcome.CLEANED, job_id=7))
    document_queue._log_step(None, document_queue._Step(outcome.MEMORY_LOW))

    assert _messages(caplog) == ["Document queue: cleaned (job 7)", "Document queue: memory_low"]


async def test_a_failed_step_keeps_its_severity_and_the_jobs_level_in_the_log_file(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """The file's ``level`` is the severity; the document's own level sits beside it."""
    await _queue_job(world)
    [job] = await document_jobs.live_jobs()

    document_queue._log_step(job, document_queue._Step(document_queue._Outcome.ERROR))

    [record] = _job_logs(caplog)
    line = json.loads(JsonLinesFormatter().format(record))
    assert (line["level"], line["extra_level"]) == ("WARNING", "normal")


def test_the_queue_never_imports_the_speech_module() -> None:
    """ADR 0031 decision 11: the injected transcriber is the only door to the server's Whisper."""
    import ast  # noqa: PLC0415 - only this test reads source

    tree = ast.parse(Path(document_queue.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}

    assert not {"server.stt", "server.tts"} & imported


# --- preemption --------------------------------------------------------------------------------


async def test_a_request_mid_batch_kills_the_child_and_the_units_are_read_again_later(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _pages(9)
    stalled = _use(monkeypatch, _Fake(texts, stall_after=2))
    job_id = await _queue_job(world)

    tick = asyncio.create_task(document_queue.run_tick(_DAY, world.transcribe, world.http_client))
    await asyncio.wait_for(stalled.started.wait(), timeout=5)
    world.gate.request_started()  # a voice turn arrives
    await asyncio.wait_for(tick, timeout=5)
    world.gate.request_finished()
    world.gate.turn_ended(_DAY)

    assert stalled.saw_cancel
    assert (await _row(job_id))[:3] == ("reading", "light", 2)  # the two staged units stay
    resumed = _use(monkeypatch, _Fake(texts))
    await _tick(world, _DAY + _QUIET, 3)
    assert resumed.calls[0] == (2, _BATCH)  # read again from where it stopped
    assert await _state(job_id) == "read"
    assert [text for _index, text, _confidence in await _unit_texts(job_id)] == texts


async def test_noise_mid_batch_interrupts_it_and_the_next_tick_goes_on_without_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0095, F-16: a request always comes first, but noise costs no quiet period."""

    async def noise(scope: Scope, _receive: Receive, _send: Send) -> None:
        await asyncio.sleep(0)  # long enough for the batch to see the request
        heard_nothing(scope)

    texts = _pages(9)
    stalled = _use(monkeypatch, _Fake(texts, stall_after=2))
    job_id = await _queue_job(world)
    served = InFlightMiddleware(noise, gate=world.gate, clock=lambda: _DAY)

    tick = asyncio.create_task(document_queue.run_tick(_DAY, world.transcribe, world.http_client))
    await asyncio.wait_for(stalled.started.wait(), timeout=5)
    await served({"type": "http", "path": "/transcribe"}, AsyncMock(), AsyncMock())
    await asyncio.wait_for(tick, timeout=5)

    assert stalled.saw_cancel
    assert (await _row(job_id))[:3] == ("reading", "light", 2)
    resumed = _use(monkeypatch, _Fake(texts))
    await _tick(world, _DAY, 3)
    assert resumed.calls[0] == (2, _BATCH)
    assert await _state(job_id) == "read"


async def test_a_job_killed_at_a_unit_and_resumed_after_a_restart_has_the_same_units(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 10)
    texts = _pages(25)
    _use(monkeypatch, _Fake(texts))
    uninterrupted = await _queue_job(world)
    await _tick(world, _DAY, 3)
    assert await _state(uninterrupted) == "read"
    expected = await _unit_texts(uninterrupted)

    stalled = _use(monkeypatch, _Fake(texts, stall_after=4))
    killed = await _queue_job(world)
    tick = asyncio.create_task(document_queue.run_tick(_DAY, world.transcribe, world.http_client))
    await asyncio.wait_for(stalled.started.wait(), timeout=5)
    world.gate.request_started()
    await asyncio.wait_for(tick, timeout=5)
    world.gate.request_finished()
    assert (await _row(killed))[2] == 4
    monkeypatch.setattr(document_queue, "_state", document_queue._State())  # a new process
    _use(monkeypatch, _Fake(texts))
    await _tick(world, _DAY, 3)

    assert await _state(killed) == "read"
    assert await _unit_texts(killed) == expected


async def test_a_batch_run_twice_leaves_no_duplicate_unit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rerun = _use(monkeypatch, _Fake(_pages(6), ignore_first=True))
    job_id = await _queue_job(world)

    await _tick(world, _DAY, 2)  # the second batch reads units 0 to 2 again

    assert [index for index, _text, _confidence in await _unit_texts(job_id)] == [0, 1, 2]
    assert (await _row(job_id))[:3] == ("reading", "light", 3)  # not advanced as if six were read
    assert rerun.calls == [(0, 3), (3, 3)]


# --- what a batch's outcome does to a job ------------------------------------------------------


async def test_a_unit_that_fails_three_times_refuses_the_job_and_deletes_its_file(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(6), fail_at=4))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(world, _DAY, 2)  # unit 3 staged, then unit 4 fails: one strike
    assert (await _row(job_id))[:5] == ("reading", "light", 4, 6, 1)
    await _tick(world, _DAY)
    assert (await _row(job_id))[4] == 2
    assert (await _state(job_id)) == "reading"
    await _tick(world, _DAY)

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

    await _tick(world, _DAY, 12)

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
    await _tick(world, _DAY, 2)  # unit 0 read, unit 1 fails once
    assert (await _row(job_id))[4] == 1

    await _tick(world, _DAY)  # unit 1 reads

    assert (await _row(job_id))[2:5] == (2, 9, 0)


async def test_a_failure_after_progress_counts_as_the_first_at_the_new_unit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = _use(monkeypatch, _Fake(_pages(9), fail_at=4))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")
    await _tick(world, _DAY, 3)  # units 0-2, then 3 staged and 4 fails (1), then 4 fails again (2)
    assert (await _row(job_id))[4] == 2

    flaky.fail_at = 5  # the job reads unit 4 and then fails at 5: progress, then a failure
    await _tick(world, _DAY)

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
    await _tick(world, _DAY, 2)  # units 0 and 1 staged and a strike at unit 2, then a second one
    assert (await _row(job_id))[2:5] == (2, 0, 2)

    crashing = _StageThenCrash(_pages(9))  # units 2-4 are staged, then the process dies
    monkeypatch.setattr(document_queue, "read_range", crashing)
    await _tick(world, _DAY)
    monkeypatch.setattr(document_queue, "_state", document_queue._State())  # a new process
    assert (await _row(job_id))[2:5] == (5, 0, 0)

    fake.fail_at = 5  # one failure at the next unit, ever
    monkeypatch.setattr(document_queue, "read_range", fake)
    await _tick(world, _DAY)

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

    await _tick(world, _DAY, 2)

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

    await _tick(world, _DAY)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("refused", document_gate.NO_TEXT, None)
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_a_refusal_outside_the_closed_reasons_is_shown_as_unreadable(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([], refuse="un motivo que nadie definio"))
    job_id = await _queue_job(world)

    await _tick(world, _DAY)

    assert (await _row(job_id))[5] == document_gate.UNREADABLE


async def test_a_document_that_projects_over_its_section_cap_is_refused_after_a_few_batches(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_batch_pages", 15)
    monkeypatch.setattr(document_sections, "MAX_PDF_SECTIONS", 35)
    fake = _use(monkeypatch, _Fake(_pages(40)))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf")

    await _tick(world, _DAY)  # 15 units: nothing is projected before 30
    assert await _state(job_id) == "reading"
    await _tick(world, _DAY)  # 30 sections in 30 units of 40: 40 sections over a cap of 35

    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_sections.TOO_LONG)
    assert fake.calls == [(0, 15), (15, 15)]  # not read to the 40th page
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_the_count_the_child_made_is_recorded_on_the_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake(_pages(7)))
    job_id = await _queue_job(world)

    await _tick(world, _DAY)

    assert (await _job(job_id)).units_total == 7


# --- the original, before the child opens it ---------------------------------------------------


async def test_a_job_whose_original_is_missing_is_refused_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    _original(world, job_id).unlink()

    await _tick(world, _DAY)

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

    await _tick(world, _DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_MISSING
    assert fake.calls == []


async def test_an_original_with_another_hash_is_refused_and_its_folder_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    _original(world, job_id).write_bytes(b"otro contenido canario")

    await _tick(world, _DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_CHANGED
    assert fake.calls == []
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_an_original_with_a_second_name_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    job_id = await _queue_job(world)
    os.link(_original(world, job_id), world.root / "alias-canario.txt")  # a hard link

    await _tick(world, _DAY)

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

    await _tick(world, _DAY)

    assert (await _row(job_id))[5] == document_jobs.ORIGINAL_CHANGED
    assert fake.calls == []
    assert target.read_bytes() == data  # what the link pointed at is untouched


async def test_an_original_the_gate_refuses_now_is_refused_with_the_gates_reason(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, _Fake(_pages(3)))
    data = b"este PDF falso no empieza con la firma de un PDF"
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", data=data)

    await _tick(world, _DAY)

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

    await _tick(world, _DAY, 2)
    assert len(hashed) == 1  # two batches, one hash
    original = _original(world, job_id)
    stat = original.stat()
    os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    await _tick(world, _DAY)  # the entry changed: it is checked in full again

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

    await _tick(world, _DAY)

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
        await _tick(world, _DAY)  # does not raise

    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    assert "OSError" in shown
    assert "disco" not in shown
    assert await _state(job_id) == "queued"
    await _tick(world, _DAY)
    assert len(fake.calls) == 1
    assert await _state(job_id) == "read"


async def test_a_job_is_never_refused_for_our_own_error_and_is_parked_for_a_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    broken = _use(monkeypatch, _Fake(_pages(3), explode=True))
    bad = await _queue_job(world)
    good = await _queue_job(world)

    await _tick(world, _DAY, document_queue.MAX_RETRIES)
    assert await _state(bad) == "reading"  # never refused, never lost
    assert len(broken.calls) == document_queue.MAX_RETRIES
    broken.explode = False
    almost = _DAY + document_queue.PARK_FOR - timedelta(seconds=1)
    await _tick(world, almost, 2)  # parked: not picked while the bound runs

    assert await _state(bad) == "reading"
    assert await _state(good) == "read"
    assert _outcomes(caplog).count("parked") == 1


async def test_a_parked_job_is_tried_again_when_the_bound_has_passed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = _use(monkeypatch, _Fake(_pages(3), explode=True))
    job_id = await _queue_job(world)
    await _tick(world, _DAY, document_queue.MAX_RETRIES)
    flaky.explode = False
    calls = len(flaky.calls)

    await _tick(world, _DAY + document_queue.PARK_FOR)  # the bound is over: one more try

    assert len(flaky.calls) == calls + 1
    assert await _state(job_id) == "read"


async def test_a_job_that_fails_again_after_its_park_is_parked_again_and_logged_once_each(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    broken = _use(monkeypatch, _Fake(_pages(3), explode=True))
    job_id = await _queue_job(world)
    await _tick(world, _DAY, document_queue.MAX_RETRIES)
    later = _DAY + document_queue.PARK_FOR

    await _tick(world, later)  # the first try after the park fails too
    calls = len(broken.calls)
    await _tick(world, later + timedelta(seconds=1), 3)  # parked again: nothing is tried

    assert len(broken.calls) == calls
    assert _outcomes(caplog).count("parked") == 2
    assert await _state(job_id) == "reading"
    for record in _job_logs(caplog):
        assert set(vars(record)) - set(vars(logging.makeLogRecord({}))) <= _CLOSED_FIELDS | {
            "message",
            "asctime",
            "request_id",
        }


async def test_a_recording_whose_transcriber_keeps_failing_is_parked_and_read_after_the_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    _minutes_per_batch(monkeypatch, 5)

    def explode(_position: int) -> None:
        raise RuntimeError("fallo canario")

    world.transcribe.on_window = explode
    job_id = await _queue_recording(world, 130)
    await _tick(world, _NIGHT, document_queue.MAX_RETRIES)
    world.transcribe.on_window = None
    heard = len(world.transcribe.wavs)

    await _tick(world, _NIGHT + document_queue.PARK_FOR - timedelta(seconds=1))
    assert len(world.transcribe.wavs) == heard  # parked: the Whisper is not asked
    assert await _state(job_id) == "reading"
    await _tick(world, _NIGHT + document_queue.PARK_FOR)

    assert await _state(job_id) == "read"
    assert _outcomes(caplog).count("parked") == 1


async def test_a_batch_that_works_clears_the_retries_of_its_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = _use(monkeypatch, _Fake(_pages(9), explode=True))
    job_id = await _queue_job(world)
    await _tick(world, _DAY, document_queue.MAX_RETRIES - 1)
    flaky.explode = False
    await _tick(world, _DAY)  # one good batch: the strikes are forgotten
    flaky.explode = True
    await _tick(world, _DAY, document_queue.MAX_RETRIES - 1)
    flaky.explode = False

    await _tick(world, _DAY, 2)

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

    await _tick(world, _DAY, 2)  # the batches of the job; the missing original is refused later
    await _tick(world, _NIGHT, 4)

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

    async def tick(now: datetime, transcribe: Transcribe, http_client: httpx.AsyncClient) -> None:
        assert transcribe is world.transcribe  # the injected ones reach every tick
        assert http_client is world.http_client
        seen.append(now)
        ticks.set()

    monkeypatch.setattr(document_queue, "run_tick", tick)
    monkeypatch.setattr(settings, "document_queue_poll_s", 0.01)

    document_queue.start_queue(transcribe=world.transcribe, http_client=world.http_client)
    document_queue.start_queue(
        transcribe=world.transcribe, http_client=world.http_client
    )  # idempotent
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

    await _tick(world, _DAY, 2)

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
    await _tick(world, _DAY)
    assert await _state(job_id) == "read"

    await _tick(world, _DAY, 3)

    assert len(fake.calls) == 1
    assert (await _job(job_id)).state is JobState.READ


# --- the review that is never done, and the folder of a job the owner ended (Plan 0093 Task 7) --


async def _read_job_aged(world: _World, monkeypatch: pytest.MonkeyPatch, days: int) -> int:
    """A job read by the worker, whose row last changed ``days`` before ``_DAY``."""
    _use(monkeypatch, _Fake(_pages(2)))
    job_id = await _queue_job(world)
    await _tick(world, _DAY)
    assert await _state(job_id) == "read"
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE document_jobs SET updated_at = ? WHERE id = ?",
            (instant_text(_DAY - timedelta(days=days)), job_id),
        )
    return job_id


async def test_a_job_read_and_never_reviewed_for_the_review_days_is_cancelled_by_the_worker(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _read_job_aged(world, monkeypatch, settings.document_queue_review_days + 1)
    assert (world.root / "queue" / str(job_id)).is_dir()

    await _tick(world, _DAY)

    row = await _row(job_id)
    assert (row[0], row[5], row[6]) == ("cancelled", document_jobs.REVIEW_EXPIRED, None)
    assert await _unit_texts(job_id) == []
    assert not (world.root / "queue" / str(job_id)).exists()


async def test_a_job_still_inside_the_review_days_is_left_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _read_job_aged(world, monkeypatch, settings.document_queue_review_days - 1)

    await _tick(world, _DAY)

    assert await _state(job_id) == "read"
    assert len(await _unit_texts(job_id)) == 2
    assert (world.root / "queue" / str(job_id)).is_dir()


async def test_the_review_days_come_from_the_setting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_queue_review_days", 3)
    job_id = await _read_job_aged(world, monkeypatch, 4)

    await _tick(world, _DAY)

    assert await _state(job_id) == "cancelled"


async def test_the_expiry_counts_from_when_the_job_was_read_not_from_when_it_was_queued(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _read_job_aged(world, monkeypatch, 1)
    async with db.transaction() as conn:  # queued a month ago, read yesterday
        await conn.execute(
            "UPDATE document_jobs SET created_at = ? WHERE id = ?",
            (instant_text(_DAY - timedelta(days=30)), job_id),
        )

    await _tick(world, _DAY)

    assert await _state(job_id) == "read"


async def test_an_expired_job_logs_closed_fields_and_never_a_name_or_a_path(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _read_job_aged(world, monkeypatch, settings.document_queue_review_days + 1)
    caplog.clear()

    await _tick(world, _DAY)

    standard = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}
    expired = [r for r in _job_logs(caplog) if getattr(r, "outcome", None) == "expired"]
    assert len(expired) == 1
    assert getattr(expired[0], "job_id") == job_id  # noqa: B009 - a log field
    for record in _job_logs(caplog):
        assert set(vars(record)) - standard <= _CLOSED_FIELDS
    shown = " ".join(record.getMessage() + repr(vars(record)) for record in caplog.records)
    for secret in (_CANARY_NAME, "pagina canaria", str(world.root)):
        assert secret not in shown


async def test_the_folder_of_a_job_the_owner_cancelled_is_deleted_by_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _read_job_aged(world, monkeypatch, 1)
    await document_jobs.finish(job_id, JobState.CANCELLED)  # what `iroko-admin docs cancel` writes
    folder = world.root / "queue" / str(job_id)
    assert folder.is_dir()  # the owner's tool never touches queue/
    caplog.clear()

    await _tick(world, _DAY)

    assert not folder.exists()
    cleaned = [r for r in _job_logs(caplog) if getattr(r, "outcome", None) == "cleaned"]
    assert [getattr(r, "job_id") for r in cleaned] == [job_id]  # noqa: B009 - a log field


async def test_the_folder_of_a_refused_job_that_stayed_is_deleted_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _read_job_aged(world, monkeypatch, 1)
    await document_jobs.finish(job_id, JobState.REFUSED, reason=document_gate.UNREADABLE)

    await _tick(world, _DAY)

    assert not (world.root / "queue" / str(job_id)).exists()


async def test_the_folders_of_live_jobs_and_unknown_entries_are_never_deleted_but_a_stored_ones_is(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = await _read_job_aged(world, monkeypatch, 1)
    approved = await _queue_job(world)
    await _tick(world, _DAY, 2)
    await _approve_job(approved)
    stored = await _queue_job(world)
    await _tick(world, _DAY, 2)
    await _approve_job(stored)
    await document_jobs.finish(stored, JobState.STORED)
    stranger = world.root / "queue" / "not-a-job"
    stranger.mkdir()
    staging = world.root / "queue" / ".staging-abc123"
    staging.write_bytes(b"x")
    unknown = world.root / "queue" / "9999"
    unknown.mkdir()

    await _tick(world, _DAY)

    for kept in (read, approved):
        assert (world.root / "queue" / str(kept)).is_dir()
    # A stored job's folder is what its store could not delete when it ended (Plan 0093 Task 8).
    assert not (world.root / "queue" / str(stored)).exists()
    assert stranger.is_dir()
    assert staging.is_file()
    assert unknown.is_dir()


async def _approve_job(job_id: int) -> None:
    async with db.transaction() as conn:
        await document_jobs.approve(
            conn, job_id, document_jobs.JobApproval(title="Informe canario", level="normal")
        )


async def test_a_folder_that_cannot_be_deleted_is_logged_once_not_every_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _read_job_aged(world, monkeypatch, 1)
    await document_jobs.finish(job_id, JobState.CANCELLED)
    monkeypatch.setattr(document_queue.files, "discard_job_folder", lambda *_a: False)
    caplog.clear()

    await _tick(world, _DAY, 3)

    left = [r for r in _job_logs(caplog) if getattr(r, "outcome", None) == "folder_left"]
    assert len(left) == 1
    assert (world.root / "queue" / str(job_id)).is_dir()


async def test_nothing_is_cancelled_or_cleaned_while_a_request_is_in_flight(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _read_job_aged(world, monkeypatch, settings.document_queue_review_days + 1)
    world.gate.request_started()

    await _tick(world, _DAY)

    assert await _state(job_id) == "read"


# --- a job the owner cancels while it is being read (fix round, SEC-M6) --------------------------


@dataclass
class _CancelledMidBatch(_Fake):
    """A reader that stages the first unit, then finds the owner cancelled the job under it."""

    job_id: int = 0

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
        await on_unit(0, self.texts[0], None)
        # What `iroko-admin docs cancel` writes: the row ends, the units go, the folder stays.
        await document_jobs.finish(self.job_id, JobState.CANCELLED, checkpoint=False)
        await on_unit(1, self.texts[1], None)  # the next unit finds the job gone
        return await super().__call__(path, rule, first, batch, on_unit=on_unit, cancel=cancel)


async def test_a_job_cancelled_while_it_is_being_read_stops_cleanly_and_leaves_no_bookkeeping(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _queue_job(world)
    fake = _CancelledMidBatch(_pages(3), job_id=job_id)
    _use(monkeypatch, fake)
    document_queue._state.retries[job_id] = 1  # an earlier error of ours, kept in memory

    await _tick(world, _DAY)

    outcomes = _outcomes(caplog)
    assert "error" not in outcomes
    assert "parked" not in outcomes
    assert "gone" in outcomes
    assert job_id not in document_queue._state.retries
    assert job_id not in document_queue._state.parked_until
    assert job_id not in document_queue._state.verified
    assert await _state(job_id) == "cancelled"
    assert await _unit_texts(job_id) == []
    folder = world.root / "queue" / str(job_id)
    assert folder.is_dir()  # the owner's tool never touches queue/

    await _tick(world, _DAY)

    assert not folder.exists()  # the next tick deletes it with the safe delete


async def test_the_worker_checkpoints_the_log_when_it_deletes_the_folder_of_an_ended_job(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's cancel leaves the checkpoint to the server: this is where it happens."""
    calls: list[str] = []

    async def until_done() -> bool:
        calls.append("checkpoint")
        return True

    monkeypatch.setattr(db, "checkpoint_wal_until_done", until_done)
    job_id = await _read_job_aged(world, monkeypatch, 1)
    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)
    assert calls == []

    await _tick(world, _DAY)
    await _tick(world, _DAY)  # nothing left to clean: no second checkpoint

    assert calls == ["checkpoint"]


# --- the log is checkpointed whenever a job ended, and a moved job is «gone» only if it ended ----


def _file_bytes(path: Path) -> bytes:
    """The database file and its write-ahead log, as someone who copied the folder would read them."""
    pieces = [path.read_bytes()]
    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        pieces.append(wal.read_bytes())
    return b"".join(pieces)


async def test_a_job_the_owner_cancelled_leaves_no_text_in_the_file_or_the_log_after_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0038: the folder may be gone already; the cancel still owes a checkpoint to the server."""
    job_id = await _read_job_aged(world, monkeypatch, 1)
    canary = _pages(2)[0].encode()
    shutil.rmtree(world.root / "queue" / str(job_id))  # nothing for the folder cleaner to do
    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)
    assert canary in _file_bytes(settings.brain_db_path)  # the test means something

    await _tick(world, _DAY)

    assert canary not in _file_bytes(settings.brain_db_path)


async def test_a_checkpoint_a_reader_postponed_is_tried_again_at_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second reader (the CLI's listing, a backup) pins the log: the debt is not marked paid."""
    job_id = await _read_job_aged(world, monkeypatch, 1)
    canary = _pages(2)[0].encode()
    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)
    reader = sqlite3.connect(settings.brain_db_path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM document_jobs").fetchone()
    try:
        await _tick(world, _DAY)  # the checkpoint is postponed: the reader holds a snapshot
    finally:
        reader.rollback()
        reader.close()
    assert canary in _file_bytes(settings.brain_db_path)  # the test means something

    await _tick(world, _DAY)  # the reader has left: the checkpoint owed is made now

    assert canary not in _file_bytes(settings.brain_db_path)


async def test_the_worker_checkpoints_once_per_batch_of_ended_jobs_not_every_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def until_done() -> bool:
        calls.append("checkpoint")
        return True

    job_id = await _read_job_aged(world, monkeypatch, 1)
    monkeypatch.setattr(db, "checkpoint_wal_until_done", until_done)
    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)

    for _ in range(3):
        await _tick(world, _DAY)

    assert calls == ["checkpoint"]


@dataclass
class _MovedWithoutEnding(_Fake):
    """A reader that finds the job moved under it, though the job is still live."""

    async def __call__(
        self,
        _path: Path,
        _rule: FormatRule,
        _first: int,
        _batch: int,
        *,
        on_unit: UnitSink,  # noqa: ARG002 - the signature of the reader it stands in for
        cancel: asyncio.Event,  # noqa: ARG002
    ) -> RangeOutcome:
        raise document_jobs.JobMovedError("moved")


async def test_a_moved_job_that_did_not_end_is_logged_as_an_error_and_left_for_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _queue_job(world)
    _use(monkeypatch, _MovedWithoutEnding(_pages(3)))

    await _tick(world, _DAY)

    outcomes = _outcomes(caplog)
    assert "error" in outcomes
    assert "gone" not in outcomes
    assert await _state(job_id) == "reading"
    assert document_queue._state.retries[job_id] == 1
