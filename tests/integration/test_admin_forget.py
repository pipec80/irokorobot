"""`iroko-admin forget` and `archive` (Plan 0086 Task 4, D-13): for good with the PIN, audited.

Canary names and an invented PIN only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.cognition.pin_credentials import hash_pin
from server.conversation_admin import render_record
from server.memory import conversation_record as record, relational_v4
from server.memory.care_contacts import ContactRole, write_contact
from server.memory.conversation_types import TurnVerdict, make_turn
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import register_path
from server.memory.forget_scope import archive_rows
from server.memory.household_authorization import bootstrap_initial_owner
from server.memory.owner_credentials import save_owner_pin_credential
from server.memory.predicate_registry import resolve_predicate
from server.memory.write_types import WriteChannel
from server.settings import settings
from server.timestamps import instant_text

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = "2026-11-17T12:00:00.000000+00:00"
_ARCHIVED = "2026-11-17T11:00:00.000000+00:00"
_PIN = "482173"
_T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)


class _Script:
    """A scripted `read_text`: returns queued answers and records the prompts."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.answers.pop(0)


def _sink() -> tuple[list[str], Callable[[str], None]]:
    lines: list[str] = []
    return lines, lines.append


@pytest.fixture
async def ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, int]]:
    """An owner with a PIN, a taste, a friend with a care contact, and three told turns.

    The first record (two turns: one names the diary-only canary, one does not) has an episode;
    the second record names the alta friend.
    """
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "forget.db")
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    owner = await upsert_entity(name="Canary Owner", type="person")
    await bootstrap_initial_owner(person_entity_id=owner, confirmed_person_entity_id=owner)
    await save_owner_pin_credential(person_entity_id=owner, credential=hash_pin(_PIN))
    likes = resolve_predicate("likes")
    assert likes is not None
    taste = await relational_v4.assert_literal_fact(
        subject_entity_id=owner,
        definition=likes,
        value="el té",
        visibility="personal",
        sensitivity="normal",
    )
    friend = await upsert_entity(name="Petirroja", type="person")
    contact = await write_contact(
        owner_entity_id=owner,
        contact_entity_id=friend,
        role=ContactRole.TRUSTED,
        phone="+56922222222",
        channel=WriteChannel.ADMIN_LOCAL,
        confirmed_at=instant_text(_T0),
    )
    turns: list[int] = []
    for seconds, heard in (
        (0, "fui al cine con Canaria"),
        (60, "hoy llovió mucho"),
        (7200, "almorcé con Petirroja"),
    ):
        turn = make_turn(
            heard,
            "qué bueno",
            voice=TurnVerdict.VERIFIED,
            correlation_id=UUID(int=seconds + 1),
            at=_T0 + timedelta(seconds=seconds),
        )
        await record.append_turn(turn, owner_entity_id=owner, now=turn.at)
        async with db.transaction() as conn:
            turn_id = await record.find_turn_id(conn, turn.correlation_id)
        assert turn_id is not None
        turns.append(turn_id)
    await record.close_idle_records(_T0 + timedelta(hours=4))
    first_record = await record.turn_record_id(turns[0])
    assert first_record is not None
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO conversation_episodes (source_record_id, owner_entity_id, visibility, "
            "sensitivity, summary, model, created_at, expires_at) "
            "VALUES (?, ?, 'personal', 'normal', 'La persona contó que vio una película.', "
            "'canary', ?, ?)",
            (first_record, owner, instant_text(_T0), instant_text(_T0 + timedelta(days=365))),
        )
        # A candidate confirmed from the first turn: its fact is the taste.
        await conn.execute(
            "INSERT INTO memory_candidates (subject_person_id, asserted_by_person_id, predicate, "
            "status, channel, source_correlation_id, proposed_at, expires_at, offer_count, "
            "promoted_fact_id, source_turn_id, resolved_at) "
            "VALUES (?, ?, 'likes', 'confirmed', 'voice_stream', ?, ?, ?, 1, ?, ?, ?)",
            (
                owner,
                owner,
                str(UUID(int=1)),
                instant_text(_T0),
                instant_text(_T0),
                taste.id,
                turns[0],
                instant_text(_T0),
            ),
        )
    await db.close_db()
    db._conn = None
    yield {
        "owner": owner,
        "taste": taste.id,
        "friend": friend,
        "contact": contact.id,
        "canary_turn": turns[0],
        "plain_turn": turns[1],
        "friend_turn": turns[2],
        "first_record": first_record,
    }
    if db._conn is not None:
        await db.close_db()
        db._conn = None


async def _run(request: AdminRequest, read: _Script, write: Callable[[str], None]) -> int:
    return await run_admin_command(
        request, read_text=read, read_secret=read, write_text=write, now=_NOW
    )


async def _count(sql: str, *params: object) -> int:
    await db.open_db()
    try:
        cursor = await db.get_conn().execute(sql, params)
        row = await cursor.fetchone()
        await cursor.close()
    finally:
        await db.close_db()
        db._conn = None
    assert row is not None
    return int(row[0])


def _forget(
    kind: str, row_id: int | None = None, *, name: str | None = None, dry_run: bool = False
) -> AdminRequest:
    return AdminRequest(command="forget", kind=kind, row_id=row_id, name=name, dry_run=dry_run)


async def test_forget_fact_deletes_it_under_the_pin_and_audits_it(ids: dict[str, int]) -> None:
    lines, write = _sink()

    code = await _run(_forget("fact", ids["taste"]), _Script(_PIN, "SI"), write)

    assert code == 0
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE operation = 'delete' AND outcome = 'applied' "
            "AND target_kind = 'pool_literal' AND field_id = ?",
            f"fact:{ids['taste']}",
        )
        == 1
    )
    assert "literal_fact" in register_path().read_text(encoding="utf-8")
    assert any("no se puede deshacer" in line for line in lines)


async def _rows() -> set[int]:
    await db.open_db()
    cursor = await db.get_conn().execute("SELECT id FROM literal_facts_v4")
    rows = {int(row[0]) for row in await cursor.fetchall()}
    await cursor.close()
    await db.close_db()
    db._conn = None
    return rows


async def test_forgetting_a_taste_announces_and_takes_every_ended_row_of_the_value(
    ids: dict[str, int],
) -> None:
    """An ended row left behind would say «ya no te gusta» of what was deleted for good."""

    async def keep(predicate: str, value: str, *, subject: int, sensitivity: str) -> int:
        definition = resolve_predicate(predicate)
        assert definition is not None
        fact = await relational_v4.assert_literal_fact(
            subject_entity_id=subject,
            definition=definition,
            value=value,
            visibility="personal",
            sensitivity=sensitivity,
        )
        return fact.id

    async def end(fact_id: int) -> int:
        assert await relational_v4.revoke_literal_fact(fact_id, revoked_at=_ARCHIVED)
        return fact_id

    owner = ids["owner"]
    await db.open_db()
    first = await end(ids["taste"])
    set_aside = await keep("likes", "té", subject=owner, sensitivity="normal")
    async with db.transaction() as conn:
        await relational_v4.archive_v4_rows(conn, facts=[set_aside], relations=[], at=_ARCHIVED)
    await end(set_aside)
    other_verb = await end(await keep("dislikes", "té", subject=owner, sensitivity="private"))
    target = await keep("likes", "té", subject=owner, sensitivity="normal")
    current = await keep("prefers", "té", subject=owner, sensitivity="normal")
    other_value = await end(await keep("likes", "el mate", subject=owner, sensitivity="normal"))
    other_subject = await end(
        await keep("likes", "té", subject=ids["friend"], sensitivity="normal")
    )
    await db.close_db()
    db._conn = None
    lines, write = _sink()

    assert await _run(_forget("fact", target), _Script(_PIN, "SI"), write) == 0

    extra = ", ".join(str(fact) for fact in sorted((first, set_aside, other_verb)))
    announced = f"También se borran 3 datos anteriores con el mismo valor ({extra})."
    assert announced in lines
    assert lines.index(announced) < lines.index("Esto no se puede deshacer.")
    assert await _rows() == {current, other_value, other_subject}


async def test_forgetting_a_taste_with_one_ended_row_says_it_in_the_singular(
    ids: dict[str, int],
) -> None:
    likes = resolve_predicate("likes")
    assert likes is not None
    await db.open_db()
    assert await relational_v4.revoke_literal_fact(ids["taste"], revoked_at=_ARCHIVED)
    again = await relational_v4.assert_literal_fact(
        subject_entity_id=ids["owner"],
        definition=likes,
        value="té",
        visibility="personal",
        sensitivity="normal",
    )
    await db.close_db()
    db._conn = None
    lines, write = _sink()

    assert await _run(_forget("fact", again.id), _Script(_PIN, "SI"), write) == 0

    assert f"También se borra 1 dato anterior con el mismo valor ({ids['taste']})." in lines
    assert await _rows() == set()


async def _told(owner: int, *turns: tuple[str, str]) -> list[int]:
    """Store ``(heard, said)`` turns and return their ids."""
    found: list[int] = []
    await db.open_db()
    for number, (heard, said) in enumerate(turns):
        turn = make_turn(
            heard,
            said,
            voice=TurnVerdict.VERIFIED,
            correlation_id=UUID(int=500 + number),
            at=_T0 + timedelta(hours=6, seconds=number),
        )
        await record.append_turn(turn, owner_entity_id=owner, now=turn.at)
        async with db.transaction() as conn:
            turn_id = await record.find_turn_id(conn, turn.correlation_id)
        assert turn_id is not None
        found.append(turn_id)
    await db.close_db()
    db._conn = None
    return found


@pytest.mark.parametrize(
    "turns, held, start",
    [
        (
            (("Me gusta mucho el Té.", "qué bueno"), ("¿te acuerdas?", "no te oí")),
            (0,),
            "El diario todavía lo dice en 1 turno. Sigue guardado; bórralo con `forget turn`",
        ),
        (
            (("me gusta el té", "qué bueno"), ("¿qué me gusta?", "Te gusta el té.")),
            (0, 1),
            "El diario todavía lo dice en 2 turnos. Siguen guardados; bórralos con `forget turn`",
        ),
    ],
)
async def test_forgetting_a_taste_names_the_diary_turns_that_still_say_it(
    ids: dict[str, int], turns: tuple[tuple[str, str], ...], held: tuple[int, ...], start: str
) -> None:
    """The turns are separate memories (ADR 0032 decision 2): named, never deleted here."""
    stored = await _told(ids["owner"], *turns)
    lines, write = _sink()

    assert await _run(_forget("fact", ids["taste"]), _Script(_PIN, "SI"), write) == 0

    announced = f"{start} ({', '.join(str(stored[at]) for at in held)})."
    assert announced in lines
    assert lines.index(announced) < lines.index("Esto no se puede deshacer.")
    assert await _count("SELECT COUNT(*) FROM conversation_turns") == 3 + len(turns)


async def test_a_taste_is_found_in_a_turn_heard_without_its_accent(ids: dict[str, int]) -> None:
    likes = resolve_predicate("likes")
    assert likes is not None
    await db.open_db()
    fact = await relational_v4.assert_literal_fact(
        subject_entity_id=ids["owner"],
        definition=likes,
        value="el maní",
        visibility="personal",
        sensitivity="normal",
    )
    await db.close_db()
    db._conn = None
    [turn] = await _told(ids["owner"], ("me gusta el mani", "qué bueno"))
    lines, write = _sink()

    assert await _run(_forget("fact", fact.id), _Script(_PIN, "SI"), write) == 0

    assert any(line.endswith(f"`forget turn` ({turn}).") for line in lines)


async def test_forgetting_a_taste_no_turn_says_adds_no_line(ids: dict[str, int]) -> None:
    """The pronoun «te» is not the taste «el té»."""
    await _told(ids["owner"], ("¿te acuerdas?", "no te oí"))
    lines, write = _sink()

    assert await _run(_forget("fact", ids["taste"]), _Script(_PIN, "SI"), write) == 0

    assert not any("diario" in line or "forget turn" in line for line in lines)


async def test_a_wrong_pin_deletes_nothing_and_audits_the_refusal(ids: dict[str, int]) -> None:
    code = await _run(
        _forget("fact", ids["taste"]), _Script("000000", "000000", "000000"), _sink()[1]
    )

    assert code == 1
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 1
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE outcome = 'refused' AND reason = 'pin'"
        )
        == 1
    )


async def test_a_dry_run_deletes_nothing(ids: dict[str, int]) -> None:
    code = await _run(_forget("fact", ids["taste"], dry_run=True), _Script(_PIN), _sink()[1])

    assert code == 1
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 1


async def test_forget_turn_takes_the_whole_episode_and_names_the_kept_fact(
    ids: dict[str, int],
) -> None:
    lines, write = _sink()

    code = await _run(_forget("turn", ids["canary_turn"]), _Script(_PIN, "SI"), write)

    assert code == 0
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["canary_turn"])
        == 0
    )
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["plain_turn"]) == 1
    )
    assert await _count("SELECT COUNT(*) FROM conversation_episodes") == 0
    assert await _count("SELECT COUNT(*) FROM memory_candidates") == 0
    # Forgetting a story keeps a fact the owner confirmed from it (ADR 0038 row 10).
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4 WHERE id = ?", ids["taste"]) == 1
    assert any(f"({ids['taste']})" in line for line in lines)


async def test_forget_person_by_name_deletes_only_what_names_the_canary(
    ids: dict[str, int],
) -> None:
    code = await _run(_forget("person", name="Canaria"), _Script(_PIN, "SI"), _sink()[1])

    assert code == 0
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["canary_turn"])
        == 0
    )
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["plain_turn"]) == 1
    )
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["friend_turn"])
        == 1
    )
    assert await _count("SELECT COUNT(*) FROM conversation_episodes") == 0
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", ids["friend"]) == 1


async def test_forget_person_by_id_deletes_the_contact_before_the_entity(
    ids: dict[str, int],
) -> None:
    code = await _run(_forget("person", ids["friend"]), _Script(_PIN, "SI"), _sink()[1])

    assert code == 0
    assert await _count("SELECT COUNT(*) FROM care_contacts") == 0
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", ids["friend"]) == 0
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", ids["friend_turn"])
        == 0
    )
    lines = register_path().read_text(encoding="utf-8").splitlines()
    assert lines[0].count("care_contact") == 1
    assert "entity" in lines[-1]


async def test_forget_person_refuses_the_owner(ids: dict[str, int]) -> None:
    lines, write = _sink()

    code = await _run(_forget("person", ids["owner"]), _Script(_PIN), write)

    assert code == 1
    assert any("enrolada" in line for line in lines)
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", ids["owner"]) == 1


async def test_archive_list_groups_by_instant_and_restore_brings_the_group_back(
    ids: dict[str, int],
) -> None:
    await db.open_db()
    async with db.transaction() as conn:
        await archive_rows(conn, facts=(ids["taste"],), at=_ARCHIVED)
    await db.close_db()
    db._conn = None
    lines, write = _sink()

    assert await _run(AdminRequest(command="archive", action="list"), _Script(_PIN), write) == 0
    assert any(line.startswith(f"{_ARCHIVED}: 1 datos") for line in lines)
    assert any("el té" in line for line in lines)

    code = await _run(
        AdminRequest(command="archive", action="restore", at=_ARCHIVED),
        _Script(_PIN, "SI"),
        _sink()[1],
    )

    assert code == 0
    assert (
        await _count(
            "SELECT COUNT(*) FROM literal_facts_v4 WHERE archived_at IS NULL AND id = ?",
            ids["taste"],
        )
        == 1
    )
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE operation = 'change' AND field_id = 'archive'"
        )
        == 1
    )


async def test_the_export_names_each_turn_by_its_id(ids: dict[str, int]) -> None:
    await db.open_db()
    try:
        view = await record.read_record(ids["first_record"])
    finally:
        await db.close_db()
        db._conn = None
    assert view is not None

    text = render_record(view, None)

    assert f"turno {ids['canary_turn']} · Persona" in text


async def test_forget_person_reaches_rows_no_turn_carries(ids: dict[str, int]) -> None:
    """A unit older than the turn rows, an archived topic and the owner's own fact that names
    the person go too (the deletion scope is not the readers' scope)."""
    await db.open_db()
    likes = resolve_predicate("likes")
    assert likes is not None
    own = await relational_v4.assert_literal_fact(
        subject_entity_id=ids["owner"], definition=likes, value="los queques de Canaria"
    )
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO recall_units (owner_entity_id, source_record_id, kind, body, said_at, "
            "visibility, sensitivity, correlation_id) VALUES (?, ?, 'turn', ?, ?, 'personal', "
            "'normal', ?)",
            (
                ids["owner"],
                ids["first_record"],
                "paseamos con Canaria",
                instant_text(_T0),
                str(UUID(int=99)),
            ),
        )
        cursor = await conn.execute(
            "INSERT INTO pending_topics (owner_entity_id, source_record_id, correlation_id, "
            "said_day, due_day, topic, state, sensitivity, created_at, archived_at) "
            "VALUES (?, ?, ?, '2026-11-17', '2026-11-18', 'Canaria', 'open', 'normal', ?, ?)",
            (ids["owner"], ids["first_record"], str(UUID(int=98)), instant_text(_T0), _ARCHIVED),
        )
        await cursor.close()
    await db.close_db()
    db._conn = None

    code = await _run(_forget("person", name="Canaria"), _Script(_PIN, "SI"), _sink()[1])

    assert code == 0
    assert await _count("SELECT COUNT(*) FROM recall_units WHERE body LIKE '%Canaria%'") == 0
    assert await _count("SELECT COUNT(*) FROM pending_topics WHERE topic = 'Canaria'") == 0
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4 WHERE id = ?", own.id) == 0
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4 WHERE id = ?", ids["taste"]) == 1


# --- review findings of Task 8 --------------------------------------------------------------------


async def test_nothing_is_shown_before_the_pin(ids: dict[str, int]) -> None:
    lines, write = _sink()

    code = await _run(_forget("person", name="Canaria"), _Script("0", "0", "0"), write)

    assert code == 1
    assert not any("turnos" in line or "contactos" in line for line in lines)
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE outcome = 'refused' AND reason = 'pin'"
        )
        == 1
    )


async def test_a_person_with_a_revoked_role_is_refused_and_nothing_is_written(
    ids: dict[str, int],
) -> None:
    await db.open_db()
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO household_role_assignments (person_entity_id, role, reason, granted_at, "
            "revoked_at) VALUES (?, 'guest', 'canary', ?, ?)",
            (ids["friend"], instant_text(_T0), instant_text(_T0)),
        )
    await db.close_db()
    db._conn = None
    lines, write = _sink()

    code = await _run(_forget("person", ids["friend"]), _Script(_PIN, "SI"), write)

    assert code == 1
    assert any("datos de identidad" in line for line in lines)
    assert not register_path().exists()
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", ids["friend"]) == 1
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE outcome = 'refused' AND reason = 'key'"
        )
        == 1
    )
    # The next command starts: nothing poisoned the register.
    assert await _run(_forget("fact", ids["taste"]), _Script(_PIN, "SI"), _sink()[1]) == 0


async def test_forget_relation_and_episode(ids: dict[str, int]) -> None:
    await db.open_db()
    relations = await relational_v4.list_active_relations(ids["owner"], include_archived=True)
    await db.close_db()
    db._conn = None
    assert relations == []  # the fixture's friend is a contact only; add a relation
    await db.open_db()
    has_sibling = resolve_predicate("has_sibling")
    assert has_sibling is not None
    relation = await relational_v4.assert_entity_relation(
        source_entity_id=ids["owner"], definition=has_sibling, target_entity_id=ids["friend"]
    )
    await db.close_db()
    db._conn = None

    assert await _run(_forget("relation", relation.id), _Script(_PIN, "SI"), _sink()[1]) == 0
    assert await _run(_forget("episode", ids["first_record"]), _Script(_PIN, "SI"), _sink()[1]) == 0

    assert await _count("SELECT COUNT(*) FROM entity_relations_v4") == 0
    assert await _count("SELECT COUNT(*) FROM conversation_episodes") == 0
    assert (
        await _count(
            "SELECT COUNT(*) FROM conversation_records WHERE id = ? AND episode_status = 'skipped'",
            ids["first_record"],
        )
        == 1
    )


async def test_archive_with_a_wrong_pin_is_audited_and_an_unknown_instant_refused(
    ids: dict[str, int],
) -> None:
    code = await _run(
        AdminRequest(command="archive", action="list"), _Script("0", "0", "0"), _sink()[1]
    )
    assert code == 1
    assert (
        await _count(
            "SELECT COUNT(*) FROM admin_audit WHERE field_id = 'archive' AND outcome = 'refused'"
        )
        == 1
    )

    lines, write = _sink()
    code = await _run(
        AdminRequest(command="archive", action="restore", at=_ARCHIVED), _Script(_PIN), write
    )
    assert code == 1
    assert any("No hay nada archivado" in line for line in lines)


async def test_forget_person_reaches_the_name_heard_with_a_final_s(ids: dict[str, int]) -> None:
    """Hardware 2026-11-18: three turns and a summary said «Canarias» and stayed."""
    await db.open_db()
    turn = make_turn(
        "no quiero saber nunca más de Canarias",
        "No tengo nada guardado de Canarias.",
        voice=TurnVerdict.VERIFIED,
        correlation_id=UUID(int=777),
        at=_T0 + timedelta(hours=5),
    )
    await record.append_turn(turn, owner_entity_id=ids["owner"], now=turn.at)
    await db.close_db()
    db._conn = None

    code = await _run(_forget("person", name="Canaria"), _Script(_PIN, "SI"), _sink()[1])

    assert code == 0
    assert (
        await _count("SELECT COUNT(*) FROM conversation_turns WHERE lower(heard) LIKE '%canari%'")
        == 0
    )
