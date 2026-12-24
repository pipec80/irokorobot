"""The conversation job asks the idle gate before every model call (Plan 0093 Task 3, D-29).

The pieces that call a model are fakes: nothing here reaches Ollama. The record is a real
temporary database, because "a conversation is open" is a database read the job still makes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from server.idle_gate import IdleGate
from server.memory import conversation_jobs, conversation_record as record
from server.memory.conversation_jobs import _Done
from server.memory.conversation_types import TurnVerdict, make_turn
from server.memory.declarative import upsert_entity
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

_QUIET = timedelta(seconds=120)
_START = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


class _Clock:
    """The job's wall clock, moved by hand."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Pieces:
    """The three pieces of the tick that call a model, replaced by fakes."""

    def __init__(self) -> None:
        self.episode = AsyncMock(return_value=_Done(1, "written"))
        self.vectors = AsyncMock(return_value=_Done(None, "embedded"))
        self.sections = AsyncMock(return_value=_Done(None, "embedded"))

    @property
    def called(self) -> list[str]:
        """The pieces that ran, in the order they are declared."""
        named = (("episode", self.episode), ("vectors", self.vectors), ("sections", self.sections))
        return [name for name, fake in named if fake.await_count]


@pytest.fixture
async def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """A temporary database with its owner; the three model-calling pieces switched on."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "jobs.db")
    monkeypatch.setattr(settings, "working_memory_idle_seconds", 180)
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    monkeypatch.setattr(settings, "conversation_episodes_enabled", True)
    monkeypatch.setattr(settings, "recall_enabled", True)
    monkeypatch.setattr(settings, "documents_enabled", True)
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    yield await upsert_entity(name="Canary Owner", type="person")
    await db.close_db()
    db._conn = None


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> IdleGate:
    """A fresh gate, armed at ``_START`` as the lifespan arms the real one."""
    fresh = IdleGate(_QUIET)
    fresh.started(_START)
    monkeypatch.setattr(conversation_jobs, "idle_gate", fresh)
    return fresh


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The job's clock, starting the moment the gate was armed."""
    hand = _Clock(_START)
    monkeypatch.setattr(conversation_jobs, "utc_now", hand)
    return hand


@pytest.fixture
def pieces(monkeypatch: pytest.MonkeyPatch) -> _Pieces:
    fakes = _Pieces()
    monkeypatch.setattr(conversation_jobs, "_write_one_episode", fakes.episode)
    monkeypatch.setattr(conversation_jobs, "_vectors", fakes.vectors)
    monkeypatch.setattr(conversation_jobs, "_sections", fakes.sections)
    return fakes


@pytest.fixture
def backfill(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """One batch of the document backfill, faked: it returns how many vectors it stored."""
    fake = AsyncMock()
    monkeypatch.setattr(conversation_jobs, "backfill_sections", fake)
    return fake


async def _tick(client: httpx.AsyncClient | None = None) -> None:
    await conversation_jobs.run_once(client or httpx.AsyncClient(), _START)


@pytest.mark.usefixtures("database")
async def test_at_start_up_no_model_is_called_inside_the_quiet_period(
    gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    clock.now = _START + _QUIET - timedelta(seconds=1)

    await _tick()

    assert pieces.called == []


@pytest.mark.usefixtures("database")
async def test_once_the_quiet_period_has_passed_every_piece_runs_in_order(
    gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    clock.now = _START + _QUIET

    await _tick()

    assert pieces.called == ["episode", "vectors", "sections"]


@pytest.mark.usefixtures("database")
async def test_a_request_in_flight_skips_the_whole_tick(
    gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    clock.now = _START + 10 * _QUIET
    gate.request_started()

    await _tick()

    assert pieces.called == []


@pytest.mark.usefixtures("database")
async def test_the_tick_after_a_turn_waits_for_the_quiet_period_counted_from_its_end(
    gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    ended = _START + 10 * _QUIET
    gate.request_started()
    gate.request_finished()
    gate.turn_ended(ended)

    clock.now = ended + _QUIET - timedelta(seconds=1)
    await _tick()
    assert pieces.called == []

    clock.now = ended + _QUIET
    await _tick()
    assert pieces.called == ["episode", "vectors", "sections"]


@pytest.mark.usefixtures("database")
async def test_a_turn_arriving_during_a_piece_stops_the_tick_before_the_next_one(
    gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    clock.now = _START + 10 * _QUIET

    async def a_turn_arrives_while_the_diary_is_written(*_args: object) -> _Done:
        gate.request_started()
        return _Done(1, "written")

    pieces.episode.side_effect = a_turn_arrives_while_the_diary_is_written

    await _tick()

    assert pieces.called == ["episode"]
    pieces.vectors.assert_not_awaited()
    pieces.sections.assert_not_awaited()


async def test_a_busy_gate_does_not_stop_the_job_closing_an_idle_conversation(
    database: int, gate: IdleGate, clock: _Clock, pieces: _Pieces
) -> None:
    """Closing a segment calls no model, so it runs first, whatever the gate says."""
    turn = make_turn(
        "hola", "hola", voice=TurnVerdict.VERIFIED, correlation_id=UUID(int=9), at=_START
    )
    await record.append_turn(turn, owner_entity_id=database, now=_START)
    gate.request_started()
    clock.now = _START + 10 * _QUIET

    await conversation_jobs.run_once(httpx.AsyncClient(), _START + timedelta(minutes=10))

    assert not await record.has_open_record()
    assert pieces.called == []


@pytest.mark.usefixtures("database")
async def test_a_skipped_tick_logs_one_closed_line_with_its_reason(
    gate: IdleGate,
    clock: _Clock,
    pieces: _Pieces,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger=conversation_jobs.logger.name)
    gate.request_started()

    await _tick()
    gate.request_finished()
    await _tick()

    skipped = [r.__dict__ for r in caplog.records if r.__dict__.get("outcome") == "skipped"]
    assert [(r["event"], r["reason"], r["piece"]) for r in skipped] == [
        ("conversation.job", "busy", "episode"),
        ("conversation.job", "quiet", "episode"),
    ]


@pytest.mark.usefixtures("database")
async def test_expiring_pending_topics_calls_no_model_so_a_closed_gate_does_not_stop_it(
    gate: IdleGate, clock: _Clock, pieces: _Pieces, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_enabled", True)
    expire = AsyncMock(return_value=0)
    monkeypatch.setattr(conversation_jobs, "delete_expired", expire)
    gate.request_started()

    await _tick()

    expire.assert_awaited_once()
    assert pieces.called == []


@pytest.mark.usefixtures("database")
async def test_the_document_backfill_runs_batches_until_nothing_is_stored(
    gate: IdleGate, clock: _Clock, backfill: AsyncMock
) -> None:
    clock.now = _START + 10 * _QUIET
    backfill.side_effect = [5, 5, 3, 0]

    await _tick()

    assert backfill.await_count == 4


@pytest.mark.usefixtures("database")
async def test_the_document_backfill_stops_at_its_budget(
    gate: IdleGate, clock: _Clock, backfill: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "document_backfill_budget_s", 60.0)
    clock.now = _START + 10 * _QUIET

    async def a_batch_of_forty_seconds(*_args: object) -> int:
        clock.now += timedelta(seconds=40)
        return 5 if backfill.await_count < 6 else 0

    backfill.side_effect = a_batch_of_forty_seconds

    await _tick()

    assert backfill.await_count == 2


@pytest.mark.usefixtures("database")
async def test_the_document_backfill_stops_when_a_turn_arrives(
    gate: IdleGate,
    clock: _Clock,
    backfill: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=conversation_jobs.logger.name)
    complete = AsyncMock(return_value=0)
    monkeypatch.setattr(conversation_jobs, "complete_reembeds", complete)
    clock.now = _START + 10 * _QUIET

    async def a_turn_arrives_during_the_batch(*_args: object) -> int:
        gate.request_started()
        return 5 if backfill.await_count < 4 else 0

    backfill.side_effect = a_turn_arrives_during_the_batch

    await _tick()

    assert backfill.await_count == 1
    complete.assert_awaited_once()
    outcomes = [
        r.__dict__["outcome"]
        for r in caplog.records
        if r.__dict__.get("piece") == "document_sections"
    ]
    assert outcomes == ["embedded"]


@pytest.mark.usefixtures("database")
async def test_the_document_backfill_stops_when_the_model_is_down(
    gate: IdleGate, clock: _Clock, backfill: AsyncMock
) -> None:
    """A batch that stores nothing ends the loop, though its sections are still pending."""
    clock.now = _START + 10 * _QUIET
    backfill.side_effect = [0]

    await _tick()

    assert backfill.await_count == 1
