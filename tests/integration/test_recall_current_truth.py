"""Recall quotes the diary and says when a quoted taste is no longer so (Plan 0097).

The longitudinal run of 2026-12-28 had the robot quote «me gusta …» as current after the owner
had corrected it. The diary is never edited (ADR 0032 decision 4). Canary tastes only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from server.cognition.identity import (
    ActivePersonContext,
    HouseholdRole,
    IdentityEvidence,
    IdentityEvidenceSource,
    PersonRecord,
    resolve_active_person,
)
from server.cognition.models import Confidence, ConfidenceBasis
from server.cognition.recall_cues import CueStrength, RecallCue
from server.memory import relational_v4
from server.memory.declarative import upsert_entity
from server.memory.household_authorization import bootstrap_initial_owner
from server.memory.predicate_registry import PredicateDefinition, resolve_predicate
from server.memory.recall_access import recall_reply
from server.memory.recall_search import RecallHit, RecallSearch
from server.memory.recall_store import RecallUnit
from server.settings import settings
from server.timestamps import instant_text

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
_SAID = _NOW - timedelta(days=2)
_CHANGED = _NOW - timedelta(days=1)
_WORDED = "Me contaste eso."
_CUE = RecallCue(strength=CueStrength.STRONG, query="que me gusta", window=None)


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "truth.db")
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    try:
        owner_id = await upsert_entity(name="Canary Owner", type="person")
        await bootstrap_initial_owner(
            person_entity_id=owner_id, confirmed_person_entity_id=owner_id
        )
        yield owner_id
    finally:
        await db.close_db()
        db._conn = None


def _actor(person_id: int) -> ActivePersonContext:
    person = PersonRecord(person_id=person_id, display_name="Canary", entity_type="person")
    evidence = IdentityEvidence(
        evidence_id=uuid4(),
        source=IdentityEvidenceSource.FACE,
        candidate_person_id=person_id,
        confidence=Confidence(score=1.0, basis=ConfidenceBasis.MEASURED, calibrated=False),
        observed_at=_NOW,
        reference="canary",
    )
    return resolve_active_person(
        evidence=(evidence,),
        lookup_person=lambda pid: person if pid == person_id else None,
        lookup_role=lambda _pid: HouseholdRole.OWNER,
        clock=lambda: _NOW,
    )


def _definition(name: str) -> PredicateDefinition:
    definition = resolve_predicate(name)
    assert definition is not None
    return definition


async def _taste(owner_id: int, value: str, predicate: str = "likes") -> int:
    fact = await relational_v4.assert_literal_fact(
        subject_entity_id=owner_id,
        definition=_definition(predicate),
        value=value,
        visibility="personal",
        sensitivity="normal",
    )
    return fact.id


async def _end(fact_id: int) -> None:
    assert await relational_v4.revoke_literal_fact(fact_id, revoked_at=instant_text(_CHANGED))


async def _spoken(owner_id: int, body: str, *, said_at: datetime = _SAID) -> str | None:
    unit = RecallUnit(id=1, record_id=1, kind="turn", body=body, said_at=said_at)
    found = RecallSearch(
        hits=(RecallHit(unit=unit, distance=0.1),), best_distance=0.1, lexical_only=False
    )
    reply = await recall_reply(
        _actor(owner_id),
        _CUE,
        question="¿Qué te dije que me gusta?",
        correlation_id=UUID(int=97),
        now=_NOW,
        client=httpx.AsyncClient(),
        search=AsyncMock(return_value=found),
        answer=AsyncMock(return_value=_WORDED),
    )
    return reply.text


@pytest.mark.parametrize(
    "predicate, value, body, note",
    [
        ("likes", "el canario azul", "Me gusta el canario azul.", "ya no te gusta el canario azul"),
        (
            "likes",
            "los canarios",
            "La persona contó que le gustan los canarios.",
            "ya no te gustan los canarios",
        ),
        (
            "dislikes",
            "el canario verde",
            "No me gusta el canario verde.",
            "ya no te desagrada el canario verde",
        ),
        (
            "prefers",
            "el canario rojo",
            "Prefiero el canario rojo.",
            "ya no prefieres el canario rojo",
        ),
    ],
)
async def test_a_quoted_taste_that_ended_is_said_to_have_changed(
    owner: int, predicate: str, value: str, body: str, note: str
) -> None:
    await _end(await _taste(owner, value, predicate))

    assert await _spoken(owner, body) == f"{_WORDED} Pero eso ya cambió: {note}."


async def test_a_taste_said_again_and_kept_again_is_current(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))
    await _taste(owner, "el canario azul")

    assert await _spoken(owner, "Me gusta el canario azul.") == _WORDED


async def test_words_said_after_the_change_get_no_note(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))

    said = await _spoken(owner, "Me gusta el canario azul.", said_at=_NOW - timedelta(hours=1))

    assert said == _WORDED


@pytest.mark.parametrize(
    "body",
    ["Me gusta el canario verde.", "Hoy pinté el canario azul."],
)
async def test_a_memory_that_does_not_state_the_taste_gets_no_note(owner: int, body: str) -> None:
    await _end(await _taste(owner, "el canario azul"))

    assert await _spoken(owner, body) == _WORDED


async def test_a_current_taste_gets_no_note(owner: int) -> None:
    await _taste(owner, "el canario azul")

    assert await _spoken(owner, "Me gusta el canario azul.") == _WORDED
