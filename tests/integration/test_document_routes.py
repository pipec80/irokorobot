"""The owner's documents through the real voice routes (Plan 0088 Task B8, D-14, D-18, D-19).

Face detection, speech, the embedder and the local model are doubles; the identity store, the
policy, the audit, the documents and their search are real. The embedder is offline, so words alone
search: the questions name the canary code «ZZK41» the section holds (ADR 0040 decision 3). Every
value is an invented canary.
"""

from __future__ import annotations

from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import numpy as np
from pydantic import SecretStr
import pytest
from server.cognition import face_authentication as face_auth
from server.cognition.identity_fusion import FusionReason
from server.cognition.response_plan import (
    DOCUMENT_RECORDED_TEXT,
    DOCUMENT_RESERVED,
    NO_MEMORY,
    NOT_IN_DOCUMENTS,
)
from server.memory import continuity, document_search, document_store
from server.memory.biometric_consent import grant_face_consent
from server.memory.conversation_consent import grant_conversation_consent
from server.memory.deletion_register import Deletion, DeletionKind, forget
from server.memory.document_followup import FOLLOWUP_SLOT
from server.memory.document_store import NewSection, NewSource
from server.personal_setup import PersonalSetupInput, PersonalSetupResult, apply_personal_setup
from server.routers import transcribe as transcribe_module
from server.settings import settings
from server.vision.faces import DetectedFace, enroll_face

from server import db, llm, llm_streaming
from tests.integration.test_recall_routes import (
    _OWNER_FACE,
    _REFUSAL,
    _client,
    _files,
    _hear,
    _see_the_owner,
    _spoken,
)
from tests.unit.test_controller_recall import _event
from tests.unit.test_recall_access import _actor as _face_actor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

_CANARY = "zzcanaryzz el repuesto ZZK41 se gira hacia la izquierda"
_ASK = "¿Qué dice el manual de la lavadora sobre el repuesto ZZK41?"
_STRONG_NOTHING = "Según mis documentos, ¿qué dice del repuesto QQX77?"
_GENERAL = "¿Qué dice la guía de Santiago sobre el metro?"
_RECALL = "¿Qué te conté del repuesto ZZK41?"
_ROUTES = ["/transcribe", "/transcribe/stream"]
_DOCUMENT_AUDIT = (
    "SELECT COUNT(*) FROM authorization_audit_events WHERE action = 'read_personal_document'"
)


@pytest.fixture
async def household(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[PersonalSetupResult, int]]:
    """A face-enrolled owner with one document holding the canary."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "documents-routes.db")
    monkeypatch.setattr(settings, "face_authentication_enabled", True)
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "recall_enabled", True)
    monkeypatch.setattr(settings, "documents_enabled", True)
    continuity.reset()
    FOLLOWUP_SLOT.reset()
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    result = await apply_personal_setup(
        PersonalSetupInput(owner_name="Canary", child_names=(), pin=SecretStr("482173"))
    )
    await grant_face_consent(result.owner_entity_id)
    await enroll_face(result.owner_entity_id, _OWNER_FACE, label="Canary")
    source = NewSource(
        owner_entity_id=result.owner_entity_id,
        title="Manual de la lavadora",
        file_sha256="b" * 64,
        format="md",
        level="normal",
        channel="admin_local",
        loaded_at="2026-11-23T12:00:00.000000+00:00",
        loaded_by_entity_id=result.owner_entity_id,
    )
    async with db.transaction() as conn:
        source_id = await document_store.insert_source(
            conn, source=source, sections=[NewSection(0, "Repuestos", _CANARY)]
        )
    yield result, source_id
    FOLLOWUP_SLOT.reset()
    continuity.reset()
    await db.close_db()
    db._conn = None


def _models(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    prompts: list[str] = []

    async def generate(_client: object, system_prompt: str, _messages: object) -> tuple[str, str]:
        prompts.append(system_prompt)
        return "Hola.", "neutral"

    async def stream(
        _client: object, messages: list[dict[str, str]], **_kwargs: object
    ) -> AsyncIterator[str]:
        prompts.append(messages[0]["content"])
        yield "Hola."

    monkeypatch.setattr(llm, "_generate_ollama", generate)
    monkeypatch.setattr(llm_streaming, "ollama_chat_stream", stream)
    monkeypatch.setattr(
        document_search, "ollama_embed", AsyncMock(side_effect=httpx.ConnectError("offline"))
    )
    monkeypatch.setattr(
        "server.memory.recall_search.ollama_embed",
        AsyncMock(side_effect=httpx.ConnectError("offline")),
    )
    return prompts


async def _count(sql: str) -> int:
    cursor = await db.get_conn().execute(sql)
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


@pytest.mark.parametrize(
    "memory_enabled, documents_enabled, expected",
    [(True, False, False), (False, True, False), (True, True, True)],
    ids=["documents-off", "memory-off", "both-on"],
)
def test_the_document_answerer_is_none_unless_both_switches_are_on(
    monkeypatch: pytest.MonkeyPatch, memory_enabled: bool, documents_enabled: bool, expected: bool
) -> None:
    monkeypatch.setattr(settings, "memory_enabled", memory_enabled)
    monkeypatch.setattr(settings, "documents_enabled", documents_enabled)

    answerer = transcribe_module._document_answerer(httpx.AsyncClient(), AsyncMock())

    assert (answerer is not None) is expected


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_document_question_names_its_document_and_asks_no_generic_model(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _ASK)
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == f"Según Manual de la lavadora: {_CANARY}"
    assert prompts == []  # no model at all: the answer quotes the section
    assert await _count(_DOCUMENT_AUDIT) == 1


@pytest.mark.parametrize("route", _ROUTES)
async def test_nothing_found_a_general_question_and_a_stranger(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _STRONG_NOTHING, _GENERAL)
    prompts = _models(monkeypatch)

    async with _client() as client:
        nothing = await client.post(route, files=_files())
        general = await client.post(route, files=_files())

    assert _spoken(nothing, route) == NOT_IN_DOCUMENTS
    assert _spoken(general, route) == "Hola."
    assert len(prompts) == 1


@pytest.mark.parametrize("route", _ROUTES)
async def test_no_face_hears_the_denial_and_nothing_is_read(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _hear(monkeypatch, "Según mis documentos, ¿qué dice del repuesto ZZK41?")
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files(with_frame=False))

    assert _spoken(response, route) == _REFUSAL
    assert "zzcanaryzz" not in response.text
    assert await _count(_DOCUMENT_AUDIT) == 0


async def test_a_recall_question_never_answers_from_a_document(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _RECALL)
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post("/transcribe", files=_files())

    assert _spoken(response, "/transcribe") == NO_MEMORY
    assert await _count(_DOCUMENT_AUDIT) == 0


async def test_the_record_keeps_the_marker_and_forgetting_leaves_no_byte(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, source_id = household
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    await grant_conversation_consent(
        result.owner_entity_id, notice_version="v1", now=datetime.now(UTC)
    )
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _ASK)
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post("/transcribe", files=_files())
    assert "ZZK41" in _spoken(response, "/transcribe")

    cursor = await db.get_conn().execute("SELECT said FROM conversation_turns")
    said = [str(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    assert said == [DOCUMENT_RECORDED_TEXT]
    assert await _count("SELECT COUNT(*) FROM recall_units") == 0

    await forget([Deletion(DeletionKind.DOCUMENT, source_id)], now=datetime.now(UTC))
    await db.close_db()
    db._conn = None

    database = settings.brain_db_path
    for path in (database, database.with_name(f"{database.name}-wal")):
        if path.exists():
            assert b"zzcanaryzz" not in path.read_bytes()
    await db.open_db()


async def _sensitive_guide(owner: int) -> None:
    source = NewSource(
        owner_entity_id=owner,
        title="Guía de cuidados",
        file_sha256="c" * 64,
        format="pdf",
        level="sensitive",
        channel="admin_local",
        loaded_at="2026-11-23T12:00:00.000000+00:00",
        loaded_by_entity_id=owner,
    )
    async with db.transaction() as conn:
        await document_store.insert_source(
            conn, source=source, sections=[NewSection(0, "", "qqsensibleqq el remedio QQR55")]
        )


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_second_face_hears_the_same_denial_with_or_without_a_sensitive_document(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """D-15 as amended: a second face leaves no identified speaker, so every document cue hears
    the generic denial, the same whether a sensitive document exists or not (no oracle)."""
    result, _ = household
    question = "¿Qué dice mi guía de cuidados sobre el remedio QQR55?"
    _models(monkeypatch)
    other = np.eye(512, dtype=np.float32)[1]
    detected = [
        DetectedFace(embedding=face, score=0.9, width=200.0) for face in (_OWNER_FACE, other)
    ]
    monkeypatch.setattr(face_auth, "_detect_faces_default", AsyncMock(return_value=detected))
    _hear(monkeypatch, question, question)

    async with _client() as client:
        without = await client.post(route, files=_files())
        await _sensitive_guide(result.owner_entity_id)
        hidden = await client.post(route, files=_files())

    assert _spoken(without, route) == _REFUSAL
    assert _spoken(hidden, route) == _spoken(without, route)
    assert "qqsensibleqq" not in hidden.text


@pytest.mark.parametrize("route", _ROUTES)
async def test_alone_the_owner_hears_the_sensitive_document(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    result, _ = household
    await _sensitive_guide(result.owner_entity_id)
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, "¿Qué dice mi guía de cuidados sobre el remedio QQR55?")
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert "qqsensibleqq" in _spoken(response, route)


# --- the follow-up and the held title (Plan 0093 Task 13, D-27, D-28), on both voice routes ------

_FOLLOWUP = "¿Y qué dice el manual sobre el repuesto ZZK41?"
_HELD = "¿Qué dice la lavadora sobre el repuesto ZZK41?"
_QUOTED = f"Según Manual de la lavadora: {_CANARY}"


@pytest.mark.parametrize(
    "memory_enabled, documents_enabled, expected",
    [(True, False, False), (False, True, False), (True, True, True)],
    ids=["documents-off", "memory-off", "both-on"],
)
def test_the_held_title_finder_is_none_unless_both_switches_are_on(
    monkeypatch: pytest.MonkeyPatch, memory_enabled: bool, documents_enabled: bool, expected: bool
) -> None:
    monkeypatch.setattr(settings, "memory_enabled", memory_enabled)
    monkeypatch.setattr(settings, "documents_enabled", documents_enabled)

    finder = transcribe_module._held_title_finder(AsyncMock())

    assert (finder is not None) is expected


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_follow_up_reads_the_same_document_through_the_whole_order(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _ASK, _FOLLOWUP)
    prompts = _models(monkeypatch)

    async with _client() as client:
        first = await client.post(route, files=_files())
        second = await client.post(route, files=_files())

    assert (_spoken(first, route), _spoken(second, route)) == (_QUOTED, _QUOTED)
    assert prompts == []  # no model, ever
    assert await _count(_DOCUMENT_AUDIT) == 2  # the follow-up has its own audit row


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_follow_up_with_no_slot_is_today_s_path(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _FOLLOWUP)
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == "Hola."
    assert len(prompts) == 1
    assert "zzcanaryzz" not in response.text
    assert await _count(_DOCUMENT_AUDIT) == 0


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_follow_up_is_no_cue_when_the_slot_belongs_to_someone_else(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    result, source_id = household
    FOLLOWUP_SLOT.remember(result.owner_entity_id + 1000, source_id, datetime.now(UTC))
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _FOLLOWUP, _FOLLOWUP)
    prompts = _models(monkeypatch)

    async with _client() as client:
        first = await client.post(route, files=_files())
        second = await client.post(route, files=_files())

    assert (_spoken(first, route), _spoken(second, route)) == ("Hola.", "Hola.")
    assert len(prompts) == 2
    assert await _count(_DOCUMENT_AUDIT) == 0
    assert not FOLLOWUP_SLOT.is_open(datetime.now(UTC))  # the other person's slot ended


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_follow_up_with_no_face_reads_nothing(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    result, source_id = household
    FOLLOWUP_SLOT.remember(result.owner_entity_id, source_id, datetime.now(UTC))
    _hear(monkeypatch, _FOLLOWUP)
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files(with_frame=False))

    assert "zzcanaryzz" not in response.text
    assert await _count(_DOCUMENT_AUDIT) == 0


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_held_title_said_with_no_cue_is_answered_from_that_document(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _HELD)
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == _QUOTED
    assert prompts == []
    assert await _count(_DOCUMENT_AUDIT) == 1


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_held_title_with_nothing_found_says_the_fixed_phrase_never_the_model(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, "¿Qué dice la lavadora sobre el repuesto QQX77?")
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == NOT_IN_DOCUMENTS
    assert prompts == []


@pytest.mark.parametrize("route", _ROUTES)
async def test_an_ordinary_sentence_or_a_common_word_question_keeps_conversing(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, "Ayer la lavadora hizo un ruido raro con el repuesto ZZK41.")
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == "Hola."
    assert len(prompts) == 1
    assert await _count(_DOCUMENT_AUDIT) == 0


@pytest.mark.parametrize("route", _ROUTES)
async def test_no_face_has_no_title_compared(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    _hear(monkeypatch, _HELD)
    prompts = _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files(with_frame=False))

    assert _spoken(response, route) == "Hola."
    assert "zzcanaryzz" not in response.text
    assert len(prompts) == 1
    assert await _count(_DOCUMENT_AUDIT) == 0


async def test_the_text_only_hint_never_compares_a_sensitive_title(
    household: tuple[PersonalSetupResult, int],
) -> None:
    """The hint runs before anyone is identified: a sensitive title would be a timing signal."""
    result, _ = household
    await _sensitive_guide(result.owner_entity_id)
    hint = transcribe_module._held_title_hint()
    assert hint is not None

    assert await hint("¿Qué dice el manual de la lavadora?")
    assert not await hint("¿Qué dice la guía de cuidados?")


# --- a question with no cue (Plan 0096 Task 2, ADR 0044 decisions 1 and 2) -------------------------

_UNCUED = "¿Hacia dónde se gira el repuesto ZZK41?"


async def _near(monkeypatch: pytest.MonkeyPatch, source_id: int) -> None:
    """The document's section and the question share one vector: the nearest there can be."""
    vector = [1.0] + [0.0] * 767
    cursor = await db.get_conn().execute(
        "SELECT id FROM document_sections WHERE source_id = ?", (source_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert await document_store.store_section_vector(
        int(row[0]), vector, model=settings.embedding_model
    )
    monkeypatch.setattr(document_search, "ollama_embed", AsyncMock(return_value=vector))


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
async def test_an_uncued_question_is_answered_only_with_its_switch_on(
    household: tuple[PersonalSetupResult, int],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    on: bool,
) -> None:
    monkeypatch.setattr(settings, "document_uncued_enabled", on)
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _UNCUED)
    prompts = _models(monkeypatch)
    await _near(monkeypatch, household[1])

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == (_QUOTED if on else "Hola.")
    assert len(prompts) == (0 if on else 1)
    assert await _count(_DOCUMENT_AUDIT) == (1 if on else 0)


@pytest.mark.parametrize("route", _ROUTES)
async def test_an_uncued_question_of_nobody_known_or_with_no_model_converses(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(settings, "document_uncued_enabled", True)
    _hear(monkeypatch, _UNCUED, _UNCUED)
    prompts = _models(monkeypatch)  # the embedder is offline: no distance is known

    async with _client() as client:
        stranger = await client.post(route, files=_files(with_frame=False))
        audited = await _count(_DOCUMENT_AUDIT)
        _see_the_owner(monkeypatch)
        no_model = await client.post(route, files=_files())

    assert [_spoken(r, route) for r in (stranger, no_model)] == ["Hola.", "Hola."]
    assert (audited, len(prompts)) == (0, 2)


async def test_an_uncued_answer_is_recorded_as_the_marker_and_never_continued(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    result, source_id = household
    monkeypatch.setattr(settings, "document_uncued_enabled", True)
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    await grant_conversation_consent(
        result.owner_entity_id, notice_version="v1", now=datetime.now(UTC)
    )
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _UNCUED, "Hoy fui al cerro.")
    prompts = _models(monkeypatch)
    await _near(monkeypatch, source_id)

    async with _client() as client:
        assert _spoken(await client.post("/transcribe", files=_files()), "/transcribe") == _QUOTED
        await client.post("/transcribe", files=_files())

    cursor = await db.get_conn().execute("SELECT said FROM conversation_turns ORDER BY id LIMIT 1")
    said = [str(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    assert said == [DOCUMENT_RECORDED_TEXT]
    assert "ZZK41" not in "".join(prompts)


# --- a sensitive title said with no cue (Plan 0096 Task 3, ADR 0044 decision 3) --------------------

_NAMES_SENSITIVE = "¿Para qué es el remedio QQR55 de la guía de cuidados?"


@pytest.mark.parametrize("route", _ROUTES)
async def test_a_sensitive_title_said_with_no_cue_is_reserved_and_never_named(
    household: tuple[PersonalSetupResult, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    route: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "document_uncued_enabled", True)
    await _sensitive_guide(household[0].owner_entity_id)
    _see_the_owner(monkeypatch)
    _hear(monkeypatch, _NAMES_SENSITIVE)
    prompts = _models(monkeypatch)
    caplog.clear()

    async with _client() as client:
        response = await client.post(route, files=_files())

    assert _spoken(response, route) == DOCUMENT_RESERVED
    assert prompts == []
    logged = [r.getMessage() for r in caplog.records if r.name.startswith("server")]
    assert not any("Guía de cuidados" in line or "qqsensibleqq" in line for line in logged)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("who", ["second-face", "nobody", "switch-off"])
async def test_a_reserved_document_is_told_to_nobody_else(
    household: tuple[PersonalSetupResult, int],
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    who: str,
) -> None:
    monkeypatch.setattr(settings, "document_uncued_enabled", who != "switch-off")
    await _sensitive_guide(household[0].owner_entity_id)
    _see_the_owner(monkeypatch)
    if who == "second-face":
        other = np.eye(512, dtype=np.float32)[1]
        detected = [
            DetectedFace(embedding=face, score=0.9, width=200.0) for face in (_OWNER_FACE, other)
        ]
        monkeypatch.setattr(face_auth, "_detect_faces_default", AsyncMock(return_value=detected))
    _hear(monkeypatch, _NAMES_SENSITIVE)
    _models(monkeypatch)

    async with _client() as client:
        response = await client.post(route, files=_files(with_frame=who != "nobody"))

    assert _spoken(response, route) == "Hola."


async def test_the_reserved_titles_are_read_only_with_no_second_face(
    household: tuple[PersonalSetupResult, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finder's own check: an identified owner with a second face in view compares nothing."""
    monkeypatch.setattr(settings, "document_uncued_enabled", True)
    owner = household[0].owner_entity_id
    await _sensitive_guide(owner)
    seen = _face_actor()
    face = seen.evidence[0].model_copy(update={"candidate_person_id": owner})
    actor = seen.model_copy(update={"person_id": owner, "evidence": (face,)})
    identity = AsyncMock()
    reserved = transcribe_module._reserved_title_finder(identity)
    assert reserved is not None
    heard = []

    for faces in (FusionReason.FACE_ONLY, FusionReason.VETO_MULTIPLE_FACES):
        identity.fused.last_reason = faces
        heard.append(await reserved(actor, _event(_NAMES_SENSITIVE)))

    assert heard == [True, False]
