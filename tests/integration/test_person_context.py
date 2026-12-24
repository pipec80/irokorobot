"""What the owner told about a relative, after the relative's name (Plan 0096 Task 7, ADR 0044 d. 5).

The search, the names and the pending topics are real; the embedder and the wording are doubles.
Canary rows only.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import partial
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from server.exceptions import LLMError
from server.memory import pending_store, recall_access, recall_answer, recall_search
from server.memory.declarative import upsert_entity
from server.memory.person_context import person_context
from server.settings import settings

from server import db
from tests.integration.test_recall_search import _LAST_WEEK, _NOW, _axis, _record, _unit
from tests.unit.test_recall_access import _actor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path

    from server.memory.pending_store import PendingSensitivity
    from server.memory.recall_access import Answerer
    from server.memory.recall_search import RecallHit

pytestmark = pytest.mark.integration

_TODAY = date(2026, 11, 4)


def _word_with(monkeypatch: pytest.MonkeyPatch, answer: Answerer) -> None:
    """Let the real recall reply word its hits with *answer*."""
    monkeypatch.setattr(
        "server.memory.person_context.recall_reply",
        partial(recall_access.recall_reply, answer=answer),
    )


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "person.db")
    monkeypatch.setattr(settings, "household_timezone", "America/Santiago")
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    monkeypatch.setattr(settings, "pending_topics_enabled", True)
    monkeypatch.setattr(recall_search, "ollama_embed", AsyncMock(return_value=_axis(0)))

    async def quote(_client: object, _question: str, hits: Sequence[RecallHit], **_: object) -> str:
        return " | ".join(hit.unit.body for hit in hits)

    _word_with(monkeypatch, quote)
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


async def _context(
    owner: int, name: str = "Zafira", relative: str | None = "hija", *, seen: bool = True
) -> str | None:
    actor = _actor()
    face = actor.evidence[0].model_copy(update={"candidate_person_id": owner})
    known = actor.model_copy(update={"person_id": owner, "evidence": (face,) if seen else ()})
    async with httpx.AsyncClient() as client:
        return await person_context(
            known, name, relative, correlation_id=uuid4(), now=_NOW, client=client
        )


async def _topic(
    owner: int,
    topic: str | None,
    *,
    due: date = _TODAY + timedelta(days=2),
    sensitivity: PendingSensitivity = "normal",
) -> int:
    record = await _record(owner)
    async with db.transaction() as conn:
        topic_id = await pending_store.insert_unnamed(
            conn,
            owner_entity_id=owner,
            record_id=record,
            correlation_id=uuid4(),
            said_day=_TODAY - timedelta(days=3),
            due_day=due,
            heard="El viernes tengo la reunión de Zafira",
            sensitivity=sensitivity,
            now=_NOW,
        )
    if topic is not None:
        assert await pending_store.set_topic(topic_id, topic)
    return topic_id


async def _audits() -> int:
    cursor = await db.get_conn().execute("SELECT COUNT(*) FROM authorization_audit_events")
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


async def test_one_memory_that_names_the_person_is_told(owner: int) -> None:
    record = await _record(owner)
    await _unit(owner, record, "Zafira empezó a tomar clases de piano.")
    await _unit(owner, record, "A Zafira le gusta el helado.", at=_LAST_WEEK)
    before = await _audits()

    text = await _context(owner)

    assert text in ("Zafira empezó a tomar clases de piano.", "A Zafira le gusta el helado.")
    assert await _audits() == before + 1


@pytest.mark.parametrize(
    "heard",
    [
        "Topacio empezó a tomar clases de piano.",
        "Los zafiras del jardín florecieron.",
        "Zafirana vino a la casa.",
        "Mi vecina y su hija fueron al parque.",
    ],
)
async def test_a_memory_of_another_person_is_never_told(owner: int, heard: str) -> None:
    await _unit(owner, await _record(owner), heard)

    assert await _context(owner) is None


@pytest.mark.parametrize(
    "name, heard",
    [
        ("Luna", "Anoche vimos la luna llena desde el patio."),
        ("Rosa", "Pinté la pieza de color rosa."),
        ("Ana", "Ana María, mi jefa, me cambió el turno."),  # nobody registered her
        ("Ana", "Mi jefa es Ana-María."),
        ("Ana", "Hoy hablé con María Ana en la feria."),
    ],
)
async def test_a_common_word_or_a_longer_name_is_not_the_person(
    owner: int, name: str, heard: str
) -> None:
    """The name counts as it is written: with its capital, and no other name beside it."""
    await _unit(owner, await _record(owner), heard)
    await _topic(owner, heard.rstrip(".")[:40])

    assert await _context(owner, name, None) is None


@pytest.mark.parametrize(
    "heard", ["Hoy Ana cantó. María no vino.", "Fui con Ana, Topacio y mi tía.", "Vi a ANA."]
)
async def test_the_name_beside_a_mark_or_opening_word_is_the_person(owner: int, heard: str) -> None:
    await _unit(owner, await _record(owner), heard)

    assert await _context(owner, "Ana", None) == heard


async def test_a_longer_name_that_holds_this_one_is_another_person(owner: int) -> None:
    await upsert_entity(name="Zafira Ópalo", type="person")
    await _unit(owner, await _record(owner), "Zafira Ópalo se cambió de casa.")

    assert await _context(owner) is None


async def test_two_people_with_the_name_tell_nothing(owner: int) -> None:
    await upsert_entity(name="Zafira", type="person")
    await upsert_entity(name="Topacio", type="person", aliases=["Zafira"])
    await _unit(owner, await _record(owner), "Zafira empezó a tomar clases de piano.")
    await _topic(owner, "la reunión de Zafira")

    assert await _context(owner) is None


async def test_mi_hija_counts_only_with_a_single_daughter_and_no_memory_by_name(
    owner: int,
) -> None:
    record = await _record(owner)
    await _unit(owner, record, "Mi hija aprendió a nadar.")

    assert await _context(owner, relative=None) is None
    assert await _context(owner) == "Mi hija aprendió a nadar."

    await _unit(owner, record, "Zafira empezó a tomar clases de piano.")

    assert await _context(owner) == "Zafira empezó a tomar clases de piano."


async def test_a_mother_is_also_mi_madre(owner: int) -> None:
    await _unit(owner, await _record(owner), "Mi madre plantó un limonero.")

    assert await _context(owner, relative="mama") == "Mi madre plantó un limonero."


async def test_a_pending_topic_that_names_them_follows(owner: int) -> None:
    await _topic(owner, "la reunión de Zafira")

    assert await _context(owner) == "Tienes pendiente: la reunión de Zafira."

    await _unit(owner, await _record(owner), "Zafira empezó a tomar clases de piano.")

    assert await _context(owner) == (
        "Zafira empezó a tomar clases de piano. Tienes pendiente: la reunión de Zafira."
    )


async def test_a_topic_not_to_be_told_is_not(owner: int) -> None:
    await _topic(owner, "el control de Zafira", sensitivity="medical")
    await _topic(owner, None)  # not named yet: the owner's own words
    await _topic(owner, "la fiesta de Zafira", due=_TODAY - timedelta(days=1))  # already past
    await _topic(owner, "la reunión de Topacio")

    assert await _context(owner) is None


async def test_a_topic_is_not_told_with_the_topics_off(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _topic(owner, "la reunión de Zafira")
    monkeypatch.setattr(settings, "pending_topics_enabled", False)

    assert await _context(owner) is None


async def test_a_speaker_with_no_face_reads_nothing(owner: int) -> None:
    await _unit(owner, await _record(owner), "Zafira empezó a tomar clases de piano.")
    await _topic(owner, "la reunión de Zafira")
    before = await _audits()

    assert await _context(owner, seen=False) is None
    assert await _audits() == before


async def test_a_failing_search_tells_nothing(owner: int, monkeypatch: pytest.MonkeyPatch) -> None:
    await _topic(owner, "la reunión de Zafira")
    monkeypatch.setattr(
        "server.memory.person_context.search_recall", AsyncMock(side_effect=RuntimeError("x"))
    )

    assert await _context(owner) is None


async def test_failing_topics_leave_the_memory(
    owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _unit(owner, await _record(owner), "Zafira empezó a tomar clases de piano.")
    monkeypatch.setattr(
        "server.memory.person_context.upcoming_topics",
        AsyncMock(side_effect=RuntimeError("Zafira")),
    )

    assert await _context(owner) == "Zafira empezó a tomar clases de piano."
    assert "Zafira" not in caplog.text


async def test_a_failing_model_gives_the_template(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _unit(owner, await _record(owner), "Zafira empezó a tomar clases de piano.")
    _word_with(monkeypatch, recall_answer.word_recall)
    monkeypatch.setattr(recall_answer, "ollama_chat", AsyncMock(side_effect=LLMError("x")))

    assert await _context(owner) == "Ayer me contaste esto: Zafira empezó a tomar clases de piano."
