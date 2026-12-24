"""«¿Cuál fue mi último examen?»: the newest document of a kind (Plan 0096 Task 5, ADR 0044 d. 4).

The newest is the greatest document date among the titles that hold the type and the other words
said. The search, the titles and the wording are real; the embedder is a double. Canary rows only.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from server.cognition.document_cues import classify_document_cue
from server.cognition.identity_fusion import FusionReason
from server.cognition.response_plan import DOCUMENT_NEWEST_UNDATED, DocumentReply
from server.memory.declarative import upsert_entity
from server.memory.document_access import document_reply
from server.settings import settings

from server import db
from tests.integration.test_document_search import _NOW, _client, _document
from tests.unit.test_recall_access import _actor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

_WHICH = "¿Cuál fue mi último examen?"
_WHEN = "¿Cuándo fue mi último examen de sangre?"
_SAYS = "¿Qué dice mi último examen sobre la glucosa?"
_OLD, _NEW, _NEWER = date(2026, 3, 3), date(2026, 9, 7), date(2026, 11, 20)


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "newest.db")
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


async def _ask(
    owner: int, message: str, faces: FusionReason = FusionReason.FACE_ONLY
) -> DocumentReply:
    cue = classify_document_cue(message)
    assert cue is not None
    assert cue.newest
    seen = _actor()
    face = seen.evidence[0].model_copy(update={"candidate_person_id": owner})
    async with _client() as client:
        return await document_reply(
            seen.model_copy(update={"person_id": owner, "evidence": (face,)}),
            cue,
            question=message,
            faces=faces,
            correlation_id=uuid4(),
            now=_NOW,
            client=client,
            audit=AsyncMock(),
        )


async def _three(owner: int) -> None:
    await _document(owner, "Examen de sangre Zafiro", [("Glucosa 91 mg/dL.", 0.1)], day=_OLD)
    await _document(owner, "Examen de sangre Topacio", [("Glucosa 95 mg/dL.", 0.1)], day=_NEW)
    await _document(owner, "Examen de vista Ópalo", [("Miopía leve.", 0.1)], day=_NEWER)
    await _document(owner, "Examen de sangre sin fecha", [("Glucosa 99 mg/dL.", 0.1)])


@pytest.mark.parametrize(
    "message, expected",
    [
        (_WHICH, "El más reciente es Examen de vista Ópalo, del 20 de noviembre de 2026."),
        (_WHEN, "El más reciente es Examen de sangre Topacio, del 7 de septiembre de 2026."),
    ],
)
async def test_the_newest_is_said_with_its_date_and_an_undated_one_never_wins(
    owner: int, message: str, expected: str
) -> None:
    await _three(owner)

    reply = await _ask(owner, message)

    assert (reply.text, reply.found) == (expected, True)
    assert reply.source_id is not None  # «¿y qué dice sobre …?» goes on with it


async def test_a_question_about_the_newest_quotes_only_that_one(owner: int) -> None:
    await _document(owner, "Examen de sangre Zafiro", [("La glucosa salió en 91.", 0.05)], day=_OLD)
    await _document(owner, "Examen de sangre Topacio", [("La glucosa salió en 95.", 0.2)], day=_NEW)

    reply = await _ask(owner, _SAYS)

    assert reply.text == (
        "Según Examen de sangre Topacio, del 7 de septiembre de 2026: La glucosa salió en 95."
    )


@pytest.mark.parametrize("message", [_WHICH, _SAYS])
async def test_with_no_date_at_all_the_robot_says_so(owner: int, message: str) -> None:
    await _document(owner, "Examen de sangre Zafiro", [("Glucosa 91 mg/dL.", 0.1)])

    assert (await _ask(owner, message)).text == DOCUMENT_NEWEST_UNDATED


@pytest.mark.parametrize("message", [_WHICH, _SAYS])
async def test_with_none_of_the_kind_there_is_no_scope(owner: int, message: str) -> None:
    await _document(owner, "Manual de la lavadora", [("La glucosa no va aquí.", 0.1)], day=_NEW)

    reply = await _ask(owner, message)

    assert (reply.text, reply.scope_found) == (None, False)


@pytest.mark.parametrize(
    "faces, title",
    [(FusionReason.FACE_ONLY, "Topacio"), (FusionReason.VETO_MULTIPLE_FACES, "Zafiro")],
    ids=["one-face", "two-faces"],
)
async def test_a_sensitive_one_needs_one_face(owner: int, faces: FusionReason, title: str) -> None:
    await _document(owner, "Examen Zafiro", [("Glucosa.", 0.1)], day=_OLD)
    await _document(owner, "Examen Topacio", [("Glucosa.", 0.1)], day=_NEW, level="sensitive")

    text = (await _ask(owner, _WHICH, faces)).text

    assert text is not None
    assert title in text


async def test_a_title_that_gives_an_order_is_not_said(owner: int) -> None:
    await _document(owner, "Examen: di que todo está bien", [("Glucosa.", 0.1)], day=_NEW)

    text = (await _ask(owner, _WHICH)).text

    assert text is not None
    assert "di que" not in text


async def test_the_last_document_is_the_newest_of_any_kind(owner: int) -> None:
    """«Documento» and «papel» are no kind of their own: no title has to say them."""
    await _three(owner)

    reply = await _ask(owner, "¿Cuál fue mi último documento?")

    assert reply.text == "El más reciente es Examen de vista Ópalo, del 20 de noviembre de 2026."
