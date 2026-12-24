"""The follow-up slot and the held-title cue (Plan 0093 Task 13, D-27, D-28, threat T1, T5, T7, T9).

The slot holds ids only and yields a source id; the answer still runs ``document_reply`` (see
``test_controller_documents`` and the real-store tests below). Canary titles only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import httpx
import pytest
from server.cognition.document_cues import DocumentCue, classify_document_cue
from server.cognition.held_titles import held_title_cue
from server.cognition.identity import (
    ActivePersonContext,
    HouseholdRole,
    IdentityEvidence,
    IdentityEvidenceSource,
    PersonRecord,
    resolve_active_person,
)
from server.cognition.identity_fusion import FusionReason
from server.cognition.models import Confidence, ConfidenceBasis
from server.cognition.recall_cues import CueStrength
from server.memory import document_store
from server.memory.declarative import upsert_entity
from server.memory.document_access import NOT_IN_DOCUMENTS, document_reply
from server.memory.document_answer import word_document
from server.memory.document_followup import FOLLOWUP_SLOT, FollowupSlot
from server.memory.document_store import DocumentLevel, NewSection, NewSource
from server.memory.household_authorization import record_authorization_decision
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from server.cognition.response_plan import DocumentReply

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
_OWNER, _OTHER = 7, 9


@pytest.fixture
def slot() -> FollowupSlot:
    return FollowupSlot()


# --- the slot -------------------------------------------------------------------------------------


def test_the_person_the_answer_was_read_for_gets_the_source_back(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)

    assert slot.source_for(_OWNER, _NOW + timedelta(seconds=5)) == 41


def test_another_identified_person_gets_nothing_and_ends_it(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)

    assert slot.source_for(_OTHER, _NOW) is None
    assert slot.source_for(_OWNER, _NOW) is None  # the owner's slot is gone too


def test_another_person_speaking_without_asking_ends_it(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)

    slot.observe(_OTHER, _NOW)

    assert slot.source_for(_OWNER, _NOW) is None


def test_an_unknown_speaker_neither_reads_nor_extends_it(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)

    assert slot.source_for(None, _NOW + timedelta(seconds=1)) is None
    slot.observe(None, _NOW + timedelta(seconds=2))

    assert slot.source_for(_OWNER, _NOW + timedelta(seconds=3)) == 41


def test_the_silence_of_the_working_memory_ends_it(
    slot: FollowupSlot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "working_memory_idle_seconds", 60)
    slot.remember(_OWNER, 41, _NOW)

    assert slot.source_for(_OWNER, _NOW + timedelta(seconds=59)) == 41
    assert slot.source_for(_OWNER, _NOW + timedelta(seconds=60)) is None


def test_a_new_answer_renews_and_replaces_it(
    slot: FollowupSlot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "working_memory_idle_seconds", 60)
    slot.remember(_OWNER, 41, _NOW)

    slot.remember(_OWNER, 42, _NOW + timedelta(seconds=50))

    assert slot.source_for(_OWNER, _NOW + timedelta(seconds=100)) == 42


def test_it_is_open_while_its_silence_has_not_run_out(slot: FollowupSlot) -> None:
    assert not slot.is_open(_NOW)
    slot.remember(_OWNER, 41, _NOW)

    assert slot.is_open(_NOW)
    assert not slot.is_open(_NOW + timedelta(seconds=settings.working_memory_idle_seconds))


def test_reset_forgets_and_a_new_slot_is_a_restart(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)
    slot.reset()

    assert slot.source_for(_OWNER, _NOW) is None
    assert FollowupSlot().source_for(_OWNER, _NOW) is None  # nothing survives a restart


def test_the_slot_holds_ids_and_its_repr_names_no_document(slot: FollowupSlot) -> None:
    slot.remember(_OWNER, 41, _NOW)

    assert repr(slot) == "FollowupSlot(open=True)"
    assert "41" not in repr(slot)
    assert set(vars(slot._followup)) == {"person_id", "source_id", "at"}


def test_the_server_has_one_slot() -> None:
    assert isinstance(FOLLOWUP_SLOT, FollowupSlot)


# --- the held title (D-28, ruling 5 and 6) --------------------------------------------------------

_TITLES = ("epicrisis canaria", "taller", "informe canario", "informe canario 2", "Manual horno")


def test_a_question_holding_every_word_of_a_title_is_a_weak_outline_cue_with_no_query() -> None:
    cue = held_title_cue("¿Qué dice la epicrisis canaria?", _TITLES)

    assert cue is not None
    assert (cue.strength, cue.outline, cue.query) == (CueStrength.WEAK, True, "")
    assert cue.named == ("epicrisis", "canaria")


def test_what_is_left_of_the_question_is_the_query() -> None:
    cue = held_title_cue("¿Qué dice la epicrisis canaria sobre la dosis de ayer?", _TITLES)

    assert cue is not None
    assert (cue.outline, cue.query) == (False, "dosis ayer")


def test_a_title_with_a_missing_word_does_not_match() -> None:
    assert held_title_cue("¿Qué dice la epicrisis sobre la dosis?", _TITLES) is None


def test_one_common_word_alone_keeps_conversing() -> None:
    assert held_title_cue("¿Cómo va el taller?", _TITLES) is None
    assert held_title_cue("¿Cuándo abre el taller de mi tío?", _TITLES) is None


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué dice el taller sobre la garantía?",  # a document verb
        "¿Qué trae el taller?",
        "¿Dónde aparece el taller en el informe?",
        "¿Qué hay en el documento del taller?",  # a type word
    ],
)
def test_one_word_title_needs_a_document_verb_or_a_type_word(message: str) -> None:
    cue = held_title_cue(message, _TITLES)

    assert cue is not None
    assert cue.named == ("taller",)


def test_the_longest_match_wins_and_alike_ones_name_the_same_words() -> None:
    cue = held_title_cue("¿Qué dice el informe canario 2 sobre la dosis?", _TITLES)

    assert cue is not None
    assert cue.named == ("informe", "canario", "2")
    assert cue.query == "dosis"


def test_the_plural_and_the_accent_of_the_speech_to_text_still_match() -> None:
    cue = held_title_cue("¿Qué dicen las Epicrisis Canarias?", ("epicrisis canaria",))

    assert cue is not None
    assert cue.outline


def test_a_title_of_nothing_but_stop_words_matches_nothing() -> None:
    assert held_title_cue("¿Qué dice el de la?", ("el de la",)) is None


def test_no_titles_no_cue() -> None:
    assert held_title_cue("¿Qué dice la epicrisis canaria?", ()) is None


# --- the real answer on a real store (ruling 8): the source id, the audit row, the levels ---------

_DIM = 768
_NOW_ISO = "2026-12-10T12:00:00.000000+00:00"


def _unit_vector() -> list[float]:
    return [1.0] + [0.0] * (_DIM - 1)


def _embedding_client(*, far: bool = False) -> httpx.AsyncClient:
    """Ollama double: the question embeds on the stored axis, or at right angles to it."""
    vector = [0.0, 1.0] + [0.0] * (_DIM - 2) if far else _unit_vector()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [vector], "prompt_eval_count": 3})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _face_actor(person_id: int) -> ActivePersonContext:
    person = PersonRecord(person_id=person_id, display_name="Canary", entity_type="person")
    evidence = IdentityEvidence(
        evidence_id=uuid4(),
        source=IdentityEvidenceSource.FACE,
        candidate_person_id=person_id,
        confidence=Confidence(score=1.0, basis=ConfidenceBasis.MEASURED, calibrated=False),
        observed_at=_NOW - timedelta(seconds=1),
        reference="canary",
        expires_at=None,
        grant_scope=None,
        grant_spent=False,
    )
    return resolve_active_person(
        evidence=(evidence,),
        lookup_person=lambda pid: person if pid == person_id else None,
        lookup_role=lambda _pid: HouseholdRole.OWNER,
        clock=lambda: _NOW,
    )


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "followup.db")
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


async def _document(
    owner_id: int, title: str, body: str, *, level: DocumentLevel = "normal"
) -> int:
    source = NewSource(
        owner_entity_id=owner_id,
        title=title,
        file_sha256=hashlib.sha256(f"{title}{body}".encode()).hexdigest(),
        format="md",
        level=level,
        channel="admin_local",
        loaded_at=_NOW_ISO,
        loaded_by_entity_id=owner_id,
    )
    async with db.transaction() as conn:
        source_id = await document_store.insert_source(
            conn, source=source, sections=[NewSection(0, "", body)]
        )
    cursor = await db.get_conn().execute(
        "SELECT id FROM document_sections WHERE source_id = ?", (source_id,)
    )
    section_id = int((await cursor.fetchone())[0])  # type: ignore[index]  # one section just stored
    await cursor.close()
    assert await document_store.store_section_vector(
        section_id, _unit_vector(), model="canary-embed"
    )
    return source_id


async def _reply(
    owner_id: int,
    message: str,
    *,
    cue: DocumentCue | None = None,
    source_id: int | None = None,
    faces: FusionReason | None = FusionReason.FACE_ONLY,
    audit: AsyncMock | None = None,
    far: bool = False,
) -> DocumentReply:
    found = cue or classify_document_cue(message)
    assert found is not None
    async with _embedding_client(far=far) as client:
        return await document_reply(
            _face_actor(owner_id),
            found,
            question=message,
            faces=faces,
            correlation_id=uuid4(),
            now=_NOW,
            client=client,
            answer=create_autospec(word_document, return_value="Según el canario: dosis."),
            audit=audit or create_autospec(record_authorization_decision),
            source_id=source_id,
        )


_FOLLOWUP = "¿Y qué dice el informe sobre la dosis?"


async def test_a_quote_names_the_one_source_it_read(owner: int) -> None:
    source = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    await _document(owner, "informe otro", "La dosis otra es de veinte gotas.")

    reply = await _reply(owner, "¿Qué dice la epicrisis canaria sobre la dosis?")

    assert (reply.found, reply.source_id) == (True, source)


async def test_an_outline_names_its_source(owner: int) -> None:
    source = await _document(owner, "manual lavadora", "Filtro de pelusas: límpielo.")

    reply = await _reply(owner, "¿Qué temas trae el manual de la lavadora?")

    assert (reply.found, reply.source_id) == (True, source)


async def test_no_sentence_that_answers_still_names_the_source(owner: int) -> None:
    source = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")

    reply = await _reply(owner, "¿Qué dice la epicrisis canaria sobre el submarino?", far=True)

    assert (reply.text, reply.scope_found, reply.source_id) == (None, True, source)


async def test_the_listing_names_no_source(owner: int) -> None:
    await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")

    reply = await _reply(owner, "¿Qué documentos tienes?")

    assert (reply.found, reply.source_id) == (True, None)


async def test_the_follow_up_reads_only_the_slot_s_source_after_the_audit_row(owner: int) -> None:
    mine = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    await _document(owner, "informe otro", "La dosis otra es de veinte gotas.")
    audit = create_autospec(record_authorization_decision)

    reply = await _reply(owner, _FOLLOWUP, source_id=mine, audit=audit)

    assert (reply.found, reply.source_id) == (True, mine)
    audit.assert_awaited_once()


async def test_a_deleted_source_is_as_no_slot(owner: int) -> None:
    gone = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM document_sources WHERE id = ?", (gone,))

    reply = await _reply(owner, _FOLLOWUP, source_id=gone)

    assert (reply.text, reply.scope_found, reply.source_id) == (None, False, None)


async def test_a_sensitive_source_is_as_no_slot_with_a_second_face(owner: int) -> None:
    secret = await _document(
        owner, "epicrisis canaria", "La dosis canaria es de diez gotas.", level="sensitive"
    )

    alone = await _reply(owner, _FOLLOWUP, source_id=secret)
    watched = await _reply(
        owner, _FOLLOWUP, source_id=secret, faces=FusionReason.VETO_MULTIPLE_FACES
    )

    assert alone.found
    assert (watched.text, watched.scope_found, watched.source_id) == (None, False, None)


async def test_a_source_of_another_owner_is_as_no_slot(owner: int) -> None:
    stranger = await upsert_entity(name="Canary Stranger", type="person")
    theirs = await _document(stranger, "informe ajeno", "La dosis ajena es de cinco gotas.")

    reply = await _reply(owner, _FOLLOWUP, source_id=theirs)

    assert (reply.text, reply.scope_found) == (None, False)


async def test_a_failing_audit_reads_nothing_on_the_follow_up(owner: int) -> None:
    mine = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    audit = create_autospec(record_authorization_decision, side_effect=RuntimeError("down"))

    reply = await _reply(owner, _FOLLOWUP, source_id=mine, audit=audit)

    assert (reply.text, reply.source_id) == (NOT_IN_DOCUMENTS, None)
    assert _evaluated(audit)


def _evaluated(audit: AsyncMock) -> bool:
    assert audit.await_args is not None
    request, decision = audit.await_args.args
    return decision.action is request.action


async def test_the_held_title_cue_runs_the_whole_order_on_the_real_store(owner: int) -> None:
    source = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    titles = [
        t.title
        for t in await document_store.readable_titles(
            owner_entity_id=owner, levels=frozenset({"normal", "sensitive"})
        )
    ]
    cue = held_title_cue("¿Qué dice la epicrisis canaria sobre la dosis?", titles)
    assert cue is not None
    audit = create_autospec(record_authorization_decision)

    reply = await _reply(
        owner, "¿Qué dice la epicrisis canaria sobre la dosis?", cue=cue, audit=audit
    )

    assert (reply.found, reply.source_id) == (True, source)
    audit.assert_awaited_once()


async def test_no_title_and_no_text_reaches_a_log(
    owner: int, caplog: pytest.LogCaptureFixture
) -> None:
    mine = await _document(owner, "epicrisis canaria", "La dosis canaria es de diez gotas.")
    caplog.set_level(logging.DEBUG)

    await _reply(owner, _FOLLOWUP, source_id=mine)
    await _reply(owner, _FOLLOWUP, source_id=mine + 99)

    assert "canaria" not in caplog.text
    assert "diez gotas" not in caplog.text
    assert "epicrisis" not in caplog.text


@pytest.mark.parametrize(
    "message", ["¿Qué receta me recomiendas para la cena?", "¿Qué receta hago hoy?"]
)
def test_a_title_of_one_type_word_does_not_take_ordinary_talk(message: str) -> None:
    assert held_title_cue(message, ["Receta"]) is None


def test_a_title_of_one_type_word_still_answers_with_a_document_verb() -> None:
    cue = held_title_cue("¿Qué dice la receta sobre la sal?", ["Receta"])
    assert cue is not None
    assert cue.query == "sal"


@pytest.mark.parametrize(
    "message, title",
    [
        ("¿Por qué me sale sangre de la nariz?", "Examen de sangre"),
        ("¿Cómo estudio para el examen de química?", "Guía de química"),
    ],
)
def test_the_word_examen_makes_no_ordinary_question_a_held_title(message: str, title: str) -> None:
    """A cue type of Plan 0096, but never a sign here: these conversed before it (final review)."""
    assert held_title_cue(message, (title,)) is None
