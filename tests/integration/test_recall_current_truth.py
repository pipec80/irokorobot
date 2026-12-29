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
from server.cognition.recall_cues import CueStrength, RecallCue, WhenKind
from server.memory import relational_v4
from server.memory.declarative import upsert_entity
from server.memory.household_authorization import bootstrap_initial_owner
from server.memory.predicate_registry import PredicateDefinition, resolve_predicate
from server.memory.recall_access import recall_reply
from server.memory.recall_search import RecallHit, RecallSearch
from server.memory.recall_store import RecallUnit, UnitKind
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


async def _taste(owner_id: int, value: str, predicate: str = "likes", **labels: str) -> int:
    fact = await relational_v4.assert_literal_fact(
        subject_entity_id=owner_id,
        definition=_definition(predicate),
        value=value,
        visibility=labels.get("visibility", "personal"),
        sensitivity=labels.get("sensitivity", "normal"),
    )
    return fact.id


async def _end(fact_id: int, *, at: datetime = _CHANGED) -> None:
    assert await relational_v4.revoke_literal_fact(fact_id, revoked_at=instant_text(at))


def _echo(body: str) -> str:
    """A worded answer that says what the first memory says."""
    return f"Me contaste esto: {body}"


async def _spoken(
    owner_id: int,
    *bodies: str,
    said_at: datetime = _SAID,
    kind: UnitKind = "turn",
    worded: str | None = None,
    cue: RecallCue = _CUE,
) -> str | None:
    hits = tuple(
        RecallHit(
            unit=RecallUnit(id=n, record_id=n, kind=kind, body=body, said_at=said_at),
            distance=0.1,
        )
        for n, body in enumerate(bodies, start=1)
    )
    found = RecallSearch(hits=hits, best_distance=0.1, lexical_only=False)
    reply = await recall_reply(
        _actor(owner_id),
        cue,
        question="¿Qué te dije que me gusta?",
        correlation_id=UUID(int=97),
        now=_NOW,
        client=httpx.AsyncClient(),
        search=AsyncMock(return_value=found),
        answer=AsyncMock(return_value=worded or _echo(bodies[0])),
    )
    return reply.text


@pytest.mark.parametrize(
    "predicate, value, body, kind, note",
    [
        (
            "likes",
            "el canario azul",
            "Me gusta mucho el canario azul.",
            "turn",
            "ya no te gusta el canario azul",
        ),
        (
            "likes",
            "los canarios",
            "La persona contó que le gustan los canarios.",
            "episode",
            "ya no te gustan los canarios",
        ),
        (
            "dislikes",
            "el canario verde",
            "No me gusta el canario verde.",
            "turn",
            "ya no te desagrada el canario verde",
        ),
        (
            "prefers",
            "el canario rojo",
            "Prefiero el canario rojo.",
            "turn",
            "ya no prefieres el canario rojo",
        ),
    ],
)
async def test_a_quoted_taste_that_ended_is_said_to_have_changed(
    owner: int, predicate: str, value: str, body: str, kind: UnitKind, note: str
) -> None:
    await _end(await _taste(owner, value, predicate))

    said = await _spoken(owner, body, kind=kind)

    assert said == f"{_echo(body)} Pero eso ya cambió: {note}."


async def test_a_replaced_taste_is_said_to_have_changed(owner: int) -> None:
    old = await _taste(owner, "el canario azul")
    new = await _taste(owner, "el canario verde")
    async with db.transaction() as conn:
        assert await relational_v4.supersede_literal_fact(
            conn, old, by=new, at=instant_text(_CHANGED)
        )

    said = await _spoken(owner, "Me gusta el canario azul.")

    note = "Pero eso ya cambió: ya no te gusta el canario azul."
    assert said == f"{_echo('Me gusta el canario azul.')} {note}"


async def test_at_most_one_change_is_said_the_latest(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"), at=_CHANGED - timedelta(hours=1))
    await _end(await _taste(owner, "el canario verde"))
    body = "Me gusta el canario azul y me gusta el canario verde."

    said = await _spoken(owner, body)

    assert said == f"{_echo(body)} Pero eso ya cambió: ya no te gusta el canario verde."


async def test_a_taste_said_again_and_kept_again_is_current(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))
    await _taste(owner, "el canario azul")

    said = await _spoken(owner, "Me gusta el canario azul.")

    assert said == _echo("Me gusta el canario azul.")


async def test_words_said_after_the_change_get_no_note(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))

    said = await _spoken(owner, "Me gusta el canario azul.", said_at=_NOW - timedelta(hours=1))

    assert said == _echo("Me gusta el canario azul.")


@pytest.mark.parametrize(
    "body, kind",
    [
        ("Me gusta el canario verde.", "turn"),
        ("Hoy pinté el canario azul.", "turn"),
        ("A mi hija Zeta le gusta el canario azul.", "turn"),
        ("La persona contó que a su hija Zeta le gusta el canario azul.", "episode"),
        ("Me gusta caminar. Zeta trajo el canario azul.", "turn"),
        ("No me gusta el canario azul.", "turn"),
    ],
)
async def test_a_memory_that_does_not_state_the_owners_taste_gets_no_note(
    owner: int, body: str, kind: UnitKind
) -> None:
    await _end(await _taste(owner, "el canario azul"))

    assert await _spoken(owner, body, kind=kind) == _echo(body)


async def test_an_answer_that_already_says_it_changed_gets_no_note(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))
    worded = "Me contaste que ya no te gusta el canario azul."

    said = await _spoken(
        owner,
        "La persona contó que ya no le gusta el canario azul.",
        "Me gusta el canario azul.",
        kind="episode",
        worded=worded,
    )

    assert said == worded


async def test_a_taste_the_answer_does_not_say_gets_no_note(owner: int) -> None:
    await _end(await _taste(owner, "el canario azul"))
    worded = "Me contaste que Zeta se mudó a Puerto Lindo."

    said = await _spoken(
        owner, "Zeta se mudó a Puerto Lindo.", "Me gusta el canario azul.", worded=worded
    )

    assert said == worded


@pytest.mark.parametrize(
    "cue",
    [
        RecallCue(strength=CueStrength.STRONG, query="canario", window=None, claimed=True),
        RecallCue(strength=CueStrength.STRONG, query="canario", window=None, when=WhenKind.TOLD),
    ],
)
async def test_a_quote_of_the_first_memory_ignores_the_others(owner: int, cue: RecallCue) -> None:
    await _end(await _taste(owner, "el canario azul"))

    said = await _spoken(owner, "Zeta trajo el canario azul.", "Me gusta el canario azul.", cue=cue)

    assert said is not None
    assert "ya cambió" not in said


@pytest.mark.parametrize(
    "labels",
    [{"sensitivity": "private"}, {"visibility": "household"}],
)
async def test_only_the_owners_ordinary_history_is_said(owner: int, labels: dict[str, str]) -> None:
    await _end(await _taste(owner, "el canario azul", **labels))

    said = await _spoken(owner, "Me gusta el canario azul.")

    assert said == _echo("Me gusta el canario azul.")


async def _archive(fact_id: int) -> None:
    async with db.transaction() as conn:
        await relational_v4.archive_v4_rows(
            conn, facts=[fact_id], relations=[], at=instant_text(_CHANGED)
        )


@pytest.mark.parametrize(
    "steps",
    [
        ("keep", "archive"),
        # The archived row is not read as history.
        ("keep", "archive", "end"),
        # The ended row is not a change while an archived one still holds the value.
        ("keep", "end", "keep", "archive"),
    ],
)
async def test_an_archived_taste_is_neither_changed_nor_ended(
    owner: int, steps: tuple[str, ...]
) -> None:
    """Set aside is not changed (Plan 0086): no «ya no» is said of it, or because of it."""
    fact = 0
    for step in steps:
        if step == "keep":
            fact = await _taste(owner, "el canario azul")
        elif step == "end":
            await _end(fact)
        else:
            await _archive(fact)

    said = await _spoken(owner, "Me gusta el canario azul.")

    assert said == _echo("Me gusta el canario azul.")


async def test_a_current_taste_gets_no_note(owner: int) -> None:
    await _taste(owner, "el canario azul")

    said = await _spoken(owner, "Me gusta el canario azul.")

    assert said == _echo("Me gusta el canario azul.")
