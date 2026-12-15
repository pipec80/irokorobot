"""The deletion register and protocol (Plan 0086 Task 3, D-12; ADR 0032 decision 6, ADR 0039).

A deletion for good survives a cut, a restart and a restore, and a reissued id is never deleted
by a second start. Canary rows only.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import errno
import hashlib
import json
import logging
import os
import re
import shutil
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from server.exceptions import BrainMemoryError
from server.memory import (
    conversation_record,
    deletion_register,
    document_jobs,
    document_originals,
    document_originals_owed,
    document_originals_sweep,
    document_store,
    recall_store,
    relational_v4,
)
from server.memory.care_contacts import ContactRole, write_contact
from server.memory.conversation_consent import grant_conversation_consent
from server.memory.conversation_types import TurnVerdict, make_turn
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import Deletion, DeletionKind, forget, replay_register
from server.memory.document_store import NewSection, NewSource, insert_source
from server.memory.predicate_registry import PredicateDefinition, resolve_predicate
from server.memory.write_types import WriteChannel
from server.settings import settings
from server.timestamps import instant_text

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    import aiosqlite

pytestmark = pytest.mark.integration

_T0 = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
_CANARY = "canario-registro-9K4Z"


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "register.db")
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    try:
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


def _definition(name: str) -> PredicateDefinition:
    definition = resolve_predicate(name)
    assert definition is not None
    return definition


async def _count(sql: str, *params: object) -> int:
    cursor = await db.get_conn().execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


async def _taste(owner: int, value: str = _CANARY) -> int:
    fact = await relational_v4.assert_literal_fact(
        subject_entity_id=owner, definition=_definition("likes"), value=value
    )
    return fact.id


async def _turn(owner: int, seconds: float = 0) -> tuple[int, int]:
    """A stored, verified turn with its recall unit; returns (record id, turn id)."""
    turn = make_turn(
        f"fuimos al cerro {_CANARY}",
        "qué bueno",
        voice=TurnVerdict.VERIFIED,
        correlation_id=UUID(int=int(seconds) + 1),
        at=_T0 + timedelta(seconds=seconds),
    )

    async def index(
        conn: aiosqlite.Connection, record_id: int, turn_id: int, appended: object
    ) -> None:
        del appended
        await recall_store.insert_turn_unit(
            conn, record_id=record_id, owner_entity_id=owner, turn=turn, turn_id=turn_id
        )

    record_id = await conversation_record.append_turn(
        turn, owner_entity_id=owner, now=turn.at, index=index
    )
    async with db.transaction() as conn:
        turn_id = await conversation_record.find_turn_id(conn, turn.correlation_id)
    assert turn_id is not None
    return record_id, turn_id


async def _episode(owner: int, record_id: int) -> None:
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO conversation_episodes (source_record_id, owner_entity_id, visibility, "
            "sensitivity, summary, model, created_at, expires_at) "
            "VALUES (?, ?, 'personal', 'normal', ?, 'canary', ?, ?)",
            (
                record_id,
                owner,
                f"La persona contó {_CANARY}.",
                instant_text(_T0),
                instant_text(_T0 + timedelta(days=365)),
            ),
        )


def _lines() -> list[dict[str, object]]:
    path = deletion_register.register_path()
    return [json.loads(raw) for raw in path.read_text(encoding="utf-8").splitlines()]


async def _restart() -> None:
    await db.close_db()
    db._conn = None
    await db.open_db()
    await db.run_migrations()


async def _backup(target: Path) -> None:
    """Copy the database as a backup, as an operator would with the server stopped."""
    await db.close_db()
    db._conn = None
    shutil.copyfile(settings.brain_db_path, target)
    await db.open_db()


async def _restore(source: Path) -> None:
    """Put a backup back in place of the database (the register file stays)."""
    await db.close_db()
    db._conn = None
    for suffix in ("-wal", "-shm"):
        settings.brain_db_path.with_name(settings.brain_db_path.name + suffix).unlink(
            missing_ok=True
        )
    shutil.copyfile(source, settings.brain_db_path)
    await db.open_db()
    await db.run_migrations()


async def test_each_kind_leaves_no_row_and_one_line_without_a_value(owner: int) -> None:
    friend = await upsert_entity(name="Canaria", type="person")
    contact = await write_contact(
        owner_entity_id=owner,
        contact_entity_id=friend,
        role=ContactRole.EMERGENCY,
        phone="+56911111111",
        channel=WriteChannel.ADMIN_LOCAL,
        confirmed_at=instant_text(_T0),
    )
    relation = await relational_v4.assert_entity_relation(
        source_entity_id=owner, definition=_definition("has_sibling"), target_entity_id=friend
    )
    fact = await _taste(owner)
    record_id, turn_id = await _turn(owner)
    second_record, _ = await _turn(owner, 3600)
    await _episode(owner, second_record)
    deletions = [
        Deletion(DeletionKind.LITERAL_FACT, fact),
        Deletion(DeletionKind.ENTITY_RELATION, relation.id),
        Deletion(DeletionKind.CARE_CONTACT, contact.id),
        Deletion(DeletionKind.ENTITY, friend),
        Deletion(DeletionKind.TURN, turn_id),
        Deletion(DeletionKind.EPISODE, second_record),
        Deletion(DeletionKind.RECORD, record_id),
    ]

    result = await forget(deletions, now=_T0)

    assert result.checkpointed is True
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0
    assert await _count("SELECT COUNT(*) FROM entity_relations_v4") == 0
    assert await _count("SELECT COUNT(*) FROM care_contacts") == 0
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", friend) == 0
    assert await _count("SELECT COUNT(*) FROM conversation_turns WHERE id = ?", turn_id) == 0
    assert await _count("SELECT COUNT(*) FROM conversation_episodes") == 0
    assert await _count("SELECT COUNT(*) FROM conversation_records WHERE id = ?", record_id) == 0
    lines = _lines()
    assert [line["kind"] for line in lines] == [d.kind.value for d in deletions]
    assert [line["seq"] for line in lines] == list(range(1, len(deletions) + 1))
    text = deletion_register.register_path().read_text(encoding="utf-8")
    assert _CANARY not in text
    assert "Canaria" not in text


async def test_a_restore_never_resurrects(owner: int, tmp_path: Path) -> None:
    fact = await _taste(owner)
    await _backup(tmp_path / "before.db")
    await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0)

    await _restore(tmp_path / "before.db")
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 1  # the backup has it

    assert await replay_register() == 1
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0
    assert await replay_register() == 0  # the marker moved


async def test_a_reissued_id_survives_a_second_start(owner: int, tmp_path: Path) -> None:
    await _backup(tmp_path / "empty.db")  # no fact yet: the next fact id is 1 here
    deleted = await _taste(owner)
    await forget([Deletion(DeletionKind.LITERAL_FACT, deleted)], now=_T0)
    await _restore(tmp_path / "empty.db")
    await replay_register()

    reissued = await _taste(owner, "el mate")  # the restored database hands out the same id
    assert reissued == deleted
    await _restart()
    assert await replay_register() == 0

    assert await _count("SELECT COUNT(*) FROM literal_facts_v4 WHERE id = ?", reissued) == 1


async def test_a_cut_after_the_append_deletes_at_the_next_start(owner: int) -> None:
    fact = await _taste(owner)
    deletion_register._append([Deletion(DeletionKind.LITERAL_FACT, fact)], instant_text(_T0))
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 1  # the cut: nothing deleted

    await _restart()
    assert await replay_register() == 1

    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0


async def test_a_half_written_last_line_is_ignored_and_replaced(owner: int) -> None:
    first = await _taste(owner)
    second = await _taste(owner, "el mate")
    await forget([Deletion(DeletionKind.LITERAL_FACT, first)], now=_T0)
    with deletion_register.register_path().open("ab") as handle:
        handle.write(b'{"seq":2,"kind":"literal_fa')

    assert await replay_register() == 0
    await forget([Deletion(DeletionKind.LITERAL_FACT, second)], now=_T0)

    assert [line["seq"] for line in _lines()] == [1, 2]
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0


async def test_an_unreadable_middle_line_refuses_the_start(owner: int) -> None:
    fact = await _taste(owner)
    await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0)
    path = deletion_register.register_path()
    path.write_text("no es una línea\n" + path.read_text(encoding="utf-8"), encoding="utf-8")

    with pytest.raises(BrainMemoryError, match="1 unreadable line") as caught:
        await replay_register()
    assert "no es" not in str(caught.value)


async def test_the_deletion_commits_under_full_and_puts_normal_back(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = await _taste(owner)
    seen: list[int] = []
    original = relational_v4.delete_literal_fact_row

    async def watching(conn: aiosqlite.Connection, row_id: int) -> int:
        cursor = await conn.execute("PRAGMA synchronous")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None
        seen.append(int(row[0]))
        return await original(conn, row_id)

    monkeypatch.setattr(
        deletion_register,
        "_DELETERS",
        MappingProxyType({**deletion_register._DELETERS, DeletionKind.LITERAL_FACT: watching}),
    )

    await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0)

    assert seen == [1, 2]  # the probe (rolled back) under NORMAL, then the deletion under FULL
    assert await _count("PRAGMA synchronous") == 1  # NORMAL


async def test_withdrawing_the_consent_and_deleting_a_record_write_their_lines(
    owner: int,
) -> None:
    await grant_conversation_consent(owner, notice_version="v1", now=_T0)
    first, _ = await _turn(owner)
    await _turn(owner, 3600)

    assert await deletion_register.forget_record(first, now=_T0) is True
    assert await deletion_register.withdraw_conversation_consent(owner, now=_T0) == 1

    assert [line["kind"] for line in _lines()] == ["record", "owner_records"]
    assert await _count("SELECT COUNT(*) FROM conversation_records") == 0
    assert (
        await _count("SELECT COUNT(*) FROM conversation_consent_grants WHERE revoked_at IS NULL")
        == 0
    )


# --- review findings of Task 8 --------------------------------------------------------------------


async def test_a_deletion_a_key_refuses_writes_no_line_and_leaves_the_start_working(
    owner: int,
) -> None:
    """A person with a revoked role still holds the RESTRICT key: refused before the append."""
    friend = await upsert_entity(name="Canaria", type="person")
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO household_role_assignments (person_entity_id, role, reason, granted_at, "
            "revoked_at) VALUES (?, 'guest', 'canary', ?, ?)",
            (friend, instant_text(_T0), instant_text(_T0)),
        )

    with pytest.raises(BrainMemoryError, match="foreign key"):
        await forget([Deletion(DeletionKind.ENTITY, friend)], now=_T0)

    assert not deletion_register.register_path().exists()
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", friend) == 1
    await _restart()
    assert await replay_register() == 0


async def test_a_replayed_line_a_key_refuses_waits_and_is_retried_at_every_start(
    owner: int,
) -> None:
    """A restored backup may hold a role a later revocation freed: the start goes on, the
    promised deletion is never dropped, and it applies by itself once the key is gone."""
    friend = await upsert_entity(name="Canaria", type="person")
    fact = await _taste(owner)
    deletion_register._append(
        [Deletion(DeletionKind.ENTITY, friend), Deletion(DeletionKind.LITERAL_FACT, fact)],
        instant_text(_T0),
    )
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO household_role_assignments (person_entity_id, role, reason, granted_at) "
            "VALUES (?, 'guest', 'canary', ?)",
            (friend, instant_text(_T0)),
        )

    assert await replay_register() == 2
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", friend) == 1
    assert await deletion_register.waiting_deletions() == 1

    await _restart()
    assert await replay_register() == 1  # tried again, still held back
    assert await deletion_register.waiting_deletions() == 1

    async with db.transaction() as conn:
        await conn.execute(
            "DELETE FROM household_role_assignments WHERE person_entity_id = ?", (friend,)
        )
    assert await replay_register() == 1
    assert await _count("SELECT COUNT(*) FROM entities WHERE id = ?", friend) == 0
    assert await deletion_register.waiting_deletions() == 0
    assert await replay_register() == 0


async def test_a_lost_register_never_reuses_a_number_the_marker_passed(owner: int) -> None:
    first = await _taste(owner)
    second = await _taste(owner, "el mate")
    await forget([Deletion(DeletionKind.LITERAL_FACT, first)], now=_T0)
    deletion_register.register_path().unlink()

    lines = deletion_register._append(
        [Deletion(DeletionKind.LITERAL_FACT, second)], instant_text(_T0), marker=1
    )

    assert lines[0].seq == 2
    assert await replay_register() == 1
    assert await _count("SELECT COUNT(*) FROM literal_facts_v4") == 0


async def test_deleting_an_episode_lets_the_purge_take_its_record_later(owner: int) -> None:
    record_id, _ = await _turn(owner)
    await conversation_record.close_idle_records(_T0 + timedelta(hours=1))
    await _episode(owner, record_id)
    await conversation_record.set_episode_status(record_id, conversation_record.EpisodeStatus.DONE)

    await forget([Deletion(DeletionKind.EPISODE, record_id)], now=_T0)
    await conversation_record.purge_records(_T0 + timedelta(days=400))

    assert await _count("SELECT COUNT(*) FROM conversation_records WHERE id = ?", record_id) == 0


async def test_forget_record_of_an_unknown_number_writes_no_line(owner: int) -> None:
    assert await deletion_register.forget_record(999, now=_T0) is False
    assert not deletion_register.register_path().exists()


async def test_the_checkpoint_is_retried_and_its_postponement_logged(
    owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []

    async def busy() -> bool:
        calls.append(1)
        return False

    monkeypatch.setattr(db, "checkpoint_wal", busy)

    assert await db.checkpoint_wal_until_done(attempts=3, pause_s=0) is False
    assert len(calls) == 3
    assert "deletion.checkpoint postponed attempts=3" in caplog.text


async def test_a_durable_transaction_that_fails_puts_normal_back(owner: int) -> None:
    with pytest.raises(RuntimeError, match="canary"):
        async with db.transaction(durable=True):
            raise RuntimeError("canary")

    assert await _count("PRAGMA synchronous") == 1


async def test_a_bool_is_not_a_register_number() -> None:
    assert deletion_register._parse('{"seq":true,"kind":"turn","id":1,"at":"x"}') is None


# --- the documents: the original goes with its source, the jobs that would bring it back too ------
# Plan 0093 Task 9 (D-12, D-14, ADR 0038 decision 4): every way a source goes leaves no original
# nobody holds and no live job that would store it again. Invented canary files, temporary folders.

_DATA = b"epicrisis canaria, texto del archivo"
_LIVE = ("queued", "reading", "read", "approved")


class _PowerCutError(BaseException):
    """The process dies here: not an ``Exception``, so nothing handles it."""


@pytest.fixture
def documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The documents folder of one test, never the real ``data/documents``."""
    root = tmp_path / "documents"
    monkeypatch.setattr(settings, "documents_dir", root)
    return root


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _keep(root: Path, data: bytes = _DATA, suffix: str = ".txt") -> Path:
    """A kept original, as ``keep_from_queue`` leaves it."""
    folder = root / "originals"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_sha(data)}{suffix}"
    path.write_bytes(data)
    return path


async def _source(person: int, data: bytes = _DATA, *, channel: str = "admin_local") -> int:
    source = NewSource(
        owner_entity_id=person,
        title="Informe canario",
        file_sha256=_sha(data),
        format="txt",
        level="normal",
        channel=channel,
        loaded_at=instant_text(_T0),
        loaded_by_entity_id=None,
    )
    async with db.transaction() as conn:
        return await insert_source(conn, source=source, sections=[NewSection(0, "", "texto")])


async def _job(
    data: bytes = _DATA,
    state: str = "queued",
    *,
    replaces: int | None = None,
    storing: bool = False,
    stored: int | None = None,
) -> int:
    """A job row in any state (the unit and the name of a live one are there to be erased)."""
    approved = state in {"approved", "stored"}
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "INSERT INTO document_jobs (file_sha256, file_name, format, lane, suggested_level, "
            "state, units_total, storing, stored_source_id, replaces_source_id, title, level, "
            "document_date, created_at, updated_at) "
            "VALUES (?, ?, 'txt', 'light', 'normal', ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _sha(data),
                "canario.txt" if state in _LIVE else None,
                state,
                int(storing),
                stored,
                replaces,
                "Informe canario" if state == "approved" else None,
                "normal" if approved else None,
                "2026-03-03" if state == "approved" else None,
                instant_text(_T0),
                instant_text(_T0),
            ),
        )
        job_id = int(cursor.lastrowid or 0)
        await cursor.close()
        if state in _LIVE:
            await conn.execute(
                "INSERT INTO document_job_units (job_id, unit_index, text) VALUES (?, 0, ?)",
                (job_id, "página canaria"),
            )
    return job_id


async def _job_row(job_id: int) -> tuple[object, ...]:
    """The job's state, claim, stored source, file name, title and unit count."""
    cursor = await db.get_conn().execute(
        "SELECT state, storing, stored_source_id, file_name, title, "
        "(SELECT COUNT(*) FROM document_job_units WHERE job_id = ?1) "
        "FROM document_jobs WHERE id = ?1",
        (job_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return tuple(row)


async def _forget_source(source_id: int) -> None:
    await forget([Deletion(DeletionKind.DOCUMENT, source_id)], now=_T0)


async def test_forgetting_a_source_deletes_its_original(owner: int, documents: Path) -> None:
    source = await _source(owner)
    kept = _keep(documents)

    await _forget_source(source)

    assert not kept.exists()
    assert not any((documents / "originals").iterdir())


async def test_the_original_goes_whatever_suffix_it_was_kept_under(
    owner: int, documents: Path
) -> None:
    source = await _source(owner)
    kept = _keep(documents, suffix=".jpeg")

    await _forget_source(source)

    assert not kept.exists()


async def test_an_original_another_stored_source_holds_stays_until_that_one_goes(
    owner: int, documents: Path
) -> None:
    other = await upsert_entity(name="Golondrina", type="person")
    mine, theirs = await _source(owner), await _source(other)
    kept = _keep(documents)

    await _forget_source(mine)
    assert kept.read_bytes() == _DATA  # the other source still reads it

    await _forget_source(theirs)
    assert not kept.exists()


async def test_an_original_the_claimed_job_replacing_it_holds_stays_until_the_job_ends(
    owner: int, documents: Path
) -> None:
    """A re-read stores the same bytes: the claimed job is the one live job a deletion keeps."""
    source = await _source(owner)
    job = await _job(state="approved", storing=True, replaces=source)
    kept = _keep(documents)

    await _forget_source(source)
    assert kept.read_bytes() == _DATA  # the job still needs it

    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE document_jobs SET state = 'cancelled', storing = 0, file_name = NULL, "
            "title = NULL, level = NULL, document_date = NULL WHERE id = ?",
            (job,),
        )
    await replay_register()  # the start-up sweep of what is still owed

    assert not kept.exists()


async def test_only_the_original_of_the_forgotten_source_is_deleted(
    owner: int, documents: Path
) -> None:
    source = await _source(owner)
    other = b"otra epicrisis canaria"
    await _source(owner, other)
    mine, theirs = _keep(documents), _keep(documents, other)
    stray = documents / "originals" / "apuntes.txt"
    stray.write_bytes(b"un archivo que no es un original")
    temporary = documents / "originals" / f".{_sha(_DATA)}.tmp"
    temporary.write_bytes(b"media copia")
    upper = documents / "originals" / f"{_sha(_DATA).upper()}.txt"
    upper.write_bytes(b"nombre en mayusculas")
    odd_suffix = documents / "originals" / f"{_sha(_DATA)}.exe"
    odd_suffix.write_bytes(b"sufijo fuera de la tabla")
    folder_like = documents / "originals" / f"{_sha(_DATA)}.pdf"
    folder_like.mkdir()
    (folder_like / "dentro.txt").write_bytes(b"algo dentro de una carpeta")  # never walked

    await _forget_source(source)

    assert not mine.exists()
    assert theirs.read_bytes() == other
    for untouched in (stray, temporary, odd_suffix):
        assert untouched.is_file()
    if upper.exists():  # a case-insensitive disk folds the name onto the first one: not ours either
        assert upper.read_bytes() in {b"nombre en mayusculas", _DATA}
    assert folder_like.is_dir()
    assert (folder_like / "dentro.txt").is_file()


async def test_an_original_with_a_second_name_loses_only_its_own_name(
    owner: int, documents: Path
) -> None:
    """A backup tool's link: the original goes, the other name and its bytes are not ours."""
    source = await _source(owner)
    kept = _keep(documents)
    second = documents / "backup-name.txt"  # outside originals/
    os.link(kept, second)

    await _forget_source(source)

    assert not kept.exists()
    assert second.read_bytes() == _DATA
    assert await document_originals_owed.owed_hashes() == []  # settled: no name of ours is left


async def test_a_move_cut_between_the_link_and_the_removal_loses_only_the_originals_name(
    owner: int, documents: Path
) -> None:
    """Both names alive (``keep_from_queue`` cut): the queue's name belongs to the job's folder."""
    source = await _source(owner)
    kept = _keep(documents)
    queue_folder = documents / "queue" / "7"
    queue_folder.mkdir(parents=True)
    queued = queue_folder / "original.txt"
    os.link(kept, queued)

    await _forget_source(source)

    assert not kept.exists()
    assert queued.read_bytes() == _DATA  # the worker's tidy of an ended job's folder deletes it
    assert await document_originals_owed.owed_hashes() == []


async def test_every_name_of_the_hash_inside_originals_goes_in_one_pass(
    owner: int, documents: Path
) -> None:
    source = await _source(owner)
    first, second = _keep(documents, suffix=".txt"), _keep(documents, suffix=".md")

    await _forget_source(source)

    assert not first.exists()
    assert not second.exists()


async def test_a_name_that_cannot_be_deleted_keeps_the_hash_owed_and_logs_one_closed_line(
    owner: int, documents: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = await _source(owner)
    stuck = documents / "originals" / f"{_sha(_DATA)}.pdf"
    stuck.mkdir(parents=True)
    (stuck / "dentro.txt").write_bytes(b"una carpeta con algo dentro")
    other = _keep(documents)  # the plain name of the same hash is still deleted
    caplog.set_level(logging.WARNING)

    await _forget_source(source)

    assert not other.exists()
    assert stuck.is_dir()
    assert await document_originals_owed.owed_hashes() == [_sha(_DATA)]
    waiting = [r for r in caplog.records if "document.original waiting" in r.getMessage()]
    assert len(waiting) == 1
    assert "count=1" in waiting[0].getMessage()
    assert _sha(_DATA) not in caplog.text
    assert str(documents) not in caplog.text

    (stuck / "dentro.txt").unlink()  # whoever put it there took it away
    await replay_register()

    assert not stuck.exists()
    assert await document_originals_owed.owed_hashes() == []


async def test_a_symbolic_link_under_the_name_is_removed_never_followed(
    owner: int, documents: Path, tmp_path: Path
) -> None:
    source = await _source(owner)
    victim = tmp_path / "ajeno.txt"
    victim.write_bytes(b"un archivo ajeno")
    folder = documents / "originals"
    folder.mkdir(parents=True)
    try:
        (folder / f"{_sha(_DATA)}.txt").symlink_to(victim)
    except OSError:
        pytest.skip("this machine may not make symbolic links")

    await _forget_source(source)

    assert not (folder / f"{_sha(_DATA)}.txt").is_symlink()
    assert victim.read_bytes() == b"un archivo ajeno"


async def test_a_source_with_no_original_is_forgotten_all_the_same(
    owner: int, documents: Path
) -> None:
    source = await _source(owner)

    result = await forget([Deletion(DeletionKind.DOCUMENT, source)], now=_T0)

    assert result.rows == 1
    assert not documents.exists()  # nothing was created to look for it


async def test_a_file_no_source_ever_named_is_never_swept(owner: int, documents: Path) -> None:
    """A lost or older database knows nothing of an original: that is no reason to delete it."""
    kept = _keep(documents)
    fact = await _taste(owner)
    await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0)

    await _restart()
    await replay_register()

    assert kept.read_bytes() == _DATA


async def test_a_cut_after_the_deletion_commits_is_finished_by_the_next_start(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner)
    kept = _keep(documents)

    async def power_cut() -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_originals_sweep, "sweep_owed_originals", power_cut)
        with pytest.raises(_PowerCutError):
            await _forget_source(source)
    assert await _count("SELECT COUNT(*) FROM document_sources") == 0  # committed
    assert kept.exists()  # the unlink never ran

    await _restart()
    await replay_register()

    assert not kept.exists()


async def test_a_failed_unlink_is_logged_closed_and_retried_at_the_next_start(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = await _source(owner)
    kept = _keep(documents)
    real = document_originals.files.discard_staged
    monkeypatch.setattr(document_originals.files, "discard_staged", lambda *_args: False)
    caplog.set_level(logging.WARNING)

    result = await forget([Deletion(DeletionKind.DOCUMENT, source)], now=_T0)

    assert result.rows == 1  # the deletion itself stands
    assert kept.exists()
    assert "document.original" in caplog.text
    assert str(documents) not in caplog.text
    assert _sha(_DATA) not in caplog.text

    monkeypatch.setattr(document_originals.files, "discard_staged", real)
    await replay_register()
    assert not kept.exists()


async def test_originals_that_is_a_link_is_not_followed_and_the_deletion_stands(
    owner: int, documents: Path, tmp_path: Path
) -> None:
    source = await _source(owner)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / f"{_sha(_DATA)}.txt"
    target.write_bytes(_DATA)
    documents.mkdir()
    try:
        (documents / "originals").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("this machine may not make symbolic links")

    result = await forget([Deletion(DeletionKind.DOCUMENT, source)], now=_T0)

    assert result.rows == 1
    assert target.read_bytes() == _DATA  # nothing outside the documents folder was touched


async def test_replaying_a_cut_line_deletes_the_source_and_then_its_original(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner)
    kept = _keep(documents)
    deletion_register._append([Deletion(DeletionKind.DOCUMENT, source)], instant_text(_T0))
    assert kept.exists()

    await _restart()
    assert await replay_register() == 1

    assert await _count("SELECT COUNT(*) FROM document_sources") == 0
    assert not kept.exists()


async def test_a_restored_backup_gets_its_deleted_source_and_its_original_deleted_again(
    owner: int, documents: Path, tmp_path: Path
) -> None:
    source = await _source(owner)
    await _backup(tmp_path / "before.db")
    await _forget_source(source)
    kept = _keep(documents)  # the file is back (a restored disk)

    await _restore(tmp_path / "before.db")
    assert await _count("SELECT COUNT(*) FROM document_sources") == 1
    await replay_register()

    assert await _count("SELECT COUNT(*) FROM document_sources") == 0
    assert not kept.exists()


async def test_deleting_the_owner_takes_the_originals_of_every_source_it_held(
    owner: int, documents: Path
) -> None:
    person = await upsert_entity(name="Golondrina", type="person")
    await _source(person)
    kept = _keep(documents)

    await forget([Deletion(DeletionKind.ENTITY, person)], now=_T0)

    assert await _count("SELECT COUNT(*) FROM document_sources") == 0
    assert not kept.exists()


async def test_deleting_sources_by_channel_leaves_the_originals_to_the_next_sweep(
    owner: int, documents: Path
) -> None:
    await _source(owner, channel="admin_local")
    kept = _keep(documents)

    async with db.transaction():
        await document_store.delete_sources_by_channel(frozenset({"admin_local"}))
    assert kept.exists()  # this path has no after-commit step of its own

    await replay_register()

    assert not kept.exists()


@pytest.mark.parametrize("state", _LIVE)
async def test_forgetting_a_source_ends_the_live_jobs_that_replace_it(
    owner: int, state: str
) -> None:
    source = await _source(owner)
    job = await _job(b"otros bytes canarios", state, replaces=source)

    await _forget_source(source)

    assert await _job_row(job) == ("cancelled", 0, None, None, None, 0)


@pytest.mark.parametrize("state", _LIVE)
async def test_forgetting_a_source_ends_the_live_jobs_with_its_bytes(
    owner: int, state: str
) -> None:
    source = await _source(owner)
    job = await _job(_DATA, state)  # no link to the source but the file itself

    await _forget_source(source)

    assert await _job_row(job) == ("cancelled", 0, None, None, None, 0)


async def test_a_job_that_stored_the_source_is_ended_with_it_claimed_or_not(
    owner: int,
) -> None:
    first, second = await _source(owner), await _source(owner, b"otros bytes canarios")
    claimed = await _job(state="approved", storing=True, stored=first)
    released = await _job(b"otros bytes canarios", "approved", stored=second)

    await _forget_source(first)
    await _forget_source(second)

    assert (await _job_row(claimed))[0] == "cancelled"
    assert (await _job_row(released))[0] == "cancelled"


async def test_the_job_doing_the_replacement_is_not_ended_by_the_deletion_it_makes(
    owner: int,
) -> None:
    """Claimed and nothing stored yet: its own register line deletes what it replaces."""
    source = await _source(owner)
    claimed = await _job(state="approved", storing=True, replaces=source)

    await _forget_source(source)

    state, storing, *_rest = await _job_row(claimed)
    assert (state, storing) == ("approved", 1)


async def test_a_job_that_already_stored_its_new_version_is_not_ended_by_the_old_ones_deletion(
    owner: int,
) -> None:
    old = await _source(owner, b"epicrisis vieja canaria")
    new = await _source(owner)
    finished = await _job(state="approved", storing=True, stored=new, replaces=old)
    released = await _job(b"otros bytes canarios", "approved", stored=new, replaces=old)

    await _forget_source(old)

    assert (await _job_row(finished))[:3] == ("approved", 1, new)
    assert (await _job_row(released))[:3] == ("approved", 0, new)


async def test_jobs_of_other_files_and_ended_jobs_are_left_as_they_are(owner: int) -> None:
    source = await _source(owner)
    other = await _job(b"otros bytes canarios", "read")
    stored = await _job(state="stored", stored=None)
    cancelled = await _job(state="cancelled")

    await _forget_source(source)

    assert (await _job_row(other))[0] == "read"
    assert (await _job_row(stored))[0] == "stored"
    assert (await _job_row(cancelled))[0] == "cancelled"


async def test_deleting_the_owner_ends_the_jobs_of_the_sources_it_cascades(owner: int) -> None:
    person = await upsert_entity(name="Golondrina", type="person")
    source = await _source(person)
    job = await _job(b"otros bytes canarios", "read", replaces=source)

    await forget([Deletion(DeletionKind.ENTITY, person)], now=_T0)

    assert (await _job_row(job))[0] == "cancelled"


async def test_the_erase_of_an_ended_job_leaves_no_byte_of_its_text_in_the_file(
    owner: int,
) -> None:
    source = await _source(owner)
    await _job(_DATA, "read", replaces=source)

    await _forget_source(source)

    await db.close_db()
    db._conn = None
    raw = b"".join(
        path.read_bytes()
        for path in settings.brain_db_path.parent.glob(settings.brain_db_path.name + "*")
    )
    await db.open_db()
    assert "página canaria".encode() not in raw
    assert b"canario.txt" not in raw


async def test_the_durable_signal_is_given_once_the_line_is_on_disk(owner: int) -> None:
    fact = await _taste(owner)
    seen: list[int] = []

    def durable() -> None:
        seen.append(len(_lines()))

    await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0, on_durable=durable)

    assert seen == [1]


async def test_the_durable_signal_is_not_given_when_a_key_refuses_before_the_line(
    owner: int,
) -> None:
    friend = await upsert_entity(name="Canaria", type="person")
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO household_role_assignments (person_entity_id, role, reason, granted_at, "
            "revoked_at) VALUES (?, 'guest', 'canary', ?, ?)",
            (friend, instant_text(_T0), instant_text(_T0)),
        )
    seen: list[int] = []

    with pytest.raises(BrainMemoryError):
        await forget(
            [Deletion(DeletionKind.ENTITY, friend)], now=_T0, on_durable=lambda: seen.append(1)
        )

    assert seen == []


async def test_the_durable_signal_stands_when_the_deletion_then_fails(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = await _taste(owner)
    seen: list[int] = []

    async def full_disk(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.ENOSPC, "disco lleno")

    monkeypatch.setattr(deletion_register, "_apply_lines", full_disk)

    with pytest.raises(OSError, match="disco lleno"):
        await forget(
            [Deletion(DeletionKind.LITERAL_FACT, fact)], now=_T0, on_durable=lambda: seen.append(1)
        )

    assert seen == [1]  # the line is on disk: the next forget or replay will apply it
    assert len(_lines()) == 1


# --- the fix round of Task 9: claim durability, owed list, trigger twins -----------------------


@asynccontextmanager
async def _spy_synchronous(seen: list[object]) -> AsyncIterator[None]:
    """Record the ``synchronous`` level every ``db.transaction`` runs under, while it is active."""
    real = db.transaction

    @asynccontextmanager
    async def spy(*, durable: bool = False) -> AsyncIterator[aiosqlite.Connection]:
        async with real(durable=durable) as conn:
            cursor = await conn.execute("PRAGMA synchronous")
            row = await cursor.fetchone()
            await cursor.close()
            seen.append(None if row is None else row[0])
            yield conn

    db.transaction = spy  # type: ignore[assignment]  # a test double with the same signature
    try:
        yield
    finally:
        db.transaction = real


async def test_the_claim_is_committed_under_full_synchronous(owner: int) -> None:
    """The register line is fsynced: the claim that exempts the job at the replay must be too."""
    job = await _job(b"bytes canarios del claim", "approved")
    seen: list[object] = []

    async with _spy_synchronous(seen):
        await document_jobs.claim_for_store(job)

    assert seen == [2]  # SQLite's FULL
    assert (await _job_row(job))[1] == 1
    cursor = await db.get_conn().execute("PRAGMA synchronous")
    assert (await cursor.fetchone() or (None,))[0] == 1  # and NORMAL is back afterwards
    await cursor.close()


async def test_a_job_that_stores_between_the_two_reads_of_the_sweep_keeps_its_original(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live first, then stored: a job goes live, then stored, so the second read sees it."""
    old = await _source(owner)
    kept = _keep(documents)
    job = await _job(state="approved", storing=True, replaces=old)  # live: holds the bytes
    raced = False

    def after_first_read(
        real: Callable[[], Awaitable[frozenset[str]]],
    ) -> Callable[[], Awaitable[frozenset[str]]]:
        async def read() -> frozenset[str]:
            nonlocal raced
            result = await real()
            if not raced:  # the worker stores the job's source and ends the job, right here
                raced = True
                stored = await _source(owner)
                async with db.transaction() as conn:
                    await conn.execute(
                        "UPDATE document_jobs SET state = 'stored', storing = 0, file_name = NULL, "
                        "title = NULL, document_date = NULL, stored_source_id = ? WHERE id = ?",
                        (stored, job),
                    )
                    await conn.execute("DELETE FROM document_job_units WHERE job_id = ?", (job,))
            return result

        return read

    monkeypatch.setattr(
        document_store, "stored_hashes", after_first_read(document_store.stored_hashes)
    )
    monkeypatch.setattr(document_jobs, "live_hashes", after_first_read(document_jobs.live_hashes))

    await _forget_source(old)

    assert raced
    assert await _count("SELECT COUNT(*) FROM document_sources") == 1
    assert kept.read_bytes() == _DATA  # the new source reads it


async def test_storing_a_source_whose_hash_is_owed_takes_the_hash_off_the_list(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner)
    kept = _keep(documents)
    monkeypatch.setattr(document_originals.files, "discard_staged", lambda *_args: False)
    await _forget_source(source)
    assert await document_originals_owed.owed_hashes() == [_sha(_DATA)]  # the unlink failed
    monkeypatch.undo()
    monkeypatch.setattr(settings, "documents_dir", documents)

    await _source(owner)  # the owner stores the same bytes again

    assert await document_originals_owed.owed_hashes() == []
    await _restart()
    await replay_register()
    assert kept.read_bytes() == _DATA


async def test_a_store_that_rolls_back_leaves_the_hash_owed(
    owner: int, documents: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner)
    _keep(documents)
    monkeypatch.setattr(document_originals.files, "discard_staged", lambda *_args: False)
    await _forget_source(source)

    new = NewSource(
        owner_entity_id=owner,
        title="Informe canario",
        file_sha256=_sha(_DATA),
        format="txt",
        level="normal",
        channel="admin_local",
        loaded_at=instant_text(_T0),
        loaded_by_entity_id=None,
    )

    async def store_then_die() -> None:
        async with db.transaction() as conn:
            await insert_source(conn, source=new, sections=[NewSection(0, "", "texto")])
            raise _PowerCutError

    with pytest.raises(_PowerCutError):
        await store_then_die()

    assert await document_originals_owed.owed_hashes() == [_sha(_DATA)]


async def test_owing_a_hash_twice_lists_it_once_and_a_bad_hash_is_refused(owner: int) -> None:
    await document_originals_owed.owe(_sha(_DATA))
    await document_originals_owed.owe(_sha(_DATA))
    assert await document_originals_owed.owed_hashes() == [_sha(_DATA)]
    with pytest.raises(ValueError, match="SHA-256"):
        await document_originals_owed.owe("../fuera")


async def test_the_trigger_writes_the_key_the_python_module_reads(owner: int) -> None:
    source = await _source(owner)
    await _forget_source(source)  # no original on disk: the hash is settled at once

    cursor = await db.get_conn().execute(
        "SELECT sql FROM sqlite_master WHERE name = 'document_sources_forgotten'"
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert f"'{document_originals_owed.OWED_ORIGINALS_KEY}'" in str(row[0])


async def test_the_trigger_lists_the_same_live_states_as_the_python_twin(owner: int) -> None:
    cursor = await db.get_conn().execute(
        "SELECT sql FROM sqlite_master WHERE name = 'document_sources_forgotten'"
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    lists = re.findall(r"state IN \(([^)]*)\)", str(row[0]))
    assert lists  # the clauses were found
    for states in lists:
        assert set(re.findall(r"'(\w+)'", states)) == {s.value for s in document_jobs.LIVE_STATES}


@pytest.mark.parametrize("state", _LIVE)
async def test_the_trigger_ends_a_job_exactly_as_finish_does(owner: int, state: str) -> None:
    """The columns the trigger erases are the ones ``finish`` erases, whatever the live state."""
    source = await _source(owner)
    by_trigger = await _job(b"bytes canarios del trigger", state, replaces=source)
    by_finish = await _job(b"bytes canarios de finish", state, replaces=source)

    await document_jobs.finish(by_finish, document_jobs.JobState.CANCELLED)
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM document_sources WHERE id = ?", (source,))

    async def ended(job_id: int) -> tuple[object, ...]:
        cursor = await db.get_conn().execute(
            "SELECT state, refusal_reason, file_name, format, lane, suggested_level, units_total, "
            "units_done, unit_failures, read_now, storing, stored_source_id, title, level, "
            "document_date, created_at, "
            "(SELECT COUNT(*) FROM document_job_units WHERE job_id = ?1) "
            "FROM document_jobs WHERE id = ?1",
            (job_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None
        return tuple(row)

    assert await ended(by_trigger) == await ended(by_finish)


async def test_the_instants_the_trigger_writes_have_the_form_python_writes(owner: int) -> None:
    source = await _source(owner)
    job = await _job(b"bytes canarios del instante", "queued", replaces=source)
    await _forget_source(source)

    python_form = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00")
    assert len(instant_text(_T0)) == 32
    assert python_form.fullmatch(instant_text(_T0))
    cursor = await db.get_conn().execute(
        "SELECT updated_at FROM document_jobs WHERE id = ?", (job,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    assert python_form.fullmatch(str(row[0]))
    await document_originals_owed.owe(_sha(b"para ver el instante de meta"))  # a Python write
    # The trigger's own meta write: owe a hash through a deletion that leaves it owed.
    source = await _source(owner, b"otros bytes del instante")
    await _forget_source(source)
    cursor = await db.get_conn().execute(
        "SELECT updated_at FROM meta WHERE key = ?", (document_originals_owed.OWED_ORIGINALS_KEY,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
