"""The staged snapshot holds no face, no voice and no half-done write (Plan 0097 D-2, D-3).

A temporary database with invented canaries only; the bytes of the copy are read as an attacker
would read them.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import shutil
import sqlite3
import threading
from typing import TYPE_CHECKING
from uuid import UUID

import numpy as np
import pytest
from server.backup import snapshot as snapshot_module, workers
from server.backup.snapshot import stage_snapshot, staging_folder
from server.exceptions import BackupError, BackupFailure
from server.memory import conversation_record, document_store
from server.memory.conversation_types import RecordedTurn, TurnVerdict
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import Deletion, DeletionKind, forget
from server.memory.predicate_registry import resolve_predicate
from server.memory.relational_v4 import assert_literal_fact
from server.settings import settings
from server.timestamps import instant_text
from server.vision.faces import enroll_face
from server.voice.voiceprints import VOICEPRINT_DIM, enroll_voiceprint
import sqlite_vec

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
_BIOMETRIC = ("face_profiles", "vec_faces", "voice_profiles")


def _unit_vector(seed: int, dimension: int) -> np.ndarray:
    values = np.random.default_rng(seed).standard_normal(dimension).astype(np.float32)
    unit: np.ndarray = (values / np.linalg.norm(values)).astype(np.float32)
    return unit


FACE_VECTOR = _unit_vector(1, 512)
REVOKED_FACE_VECTOR = _unit_vector(2, 512)
VOICE_VECTOR = _unit_vector(3, VOICEPRINT_DIM)


@dataclass(frozen=True)
class Household:
    data: Path
    owner: int
    fact_id: int


@pytest.fixture
async def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Household]:
    """An owner with a face, a voice, a fact, a turn and a document."""
    data = tmp_path / "data"
    monkeypatch.setattr(settings, "brain_db_path", data / "omnibot.db")
    monkeypatch.setattr(settings, "documents_dir", data / "documents")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await _populate(data)
    finally:
        await db.close_db()
        db._conn = None


async def _populate(data: Path) -> Household:
    owner = await upsert_entity(name="Canary Owner", type="person")
    await enroll_face(owner, FACE_VECTOR, "Canary Owner")
    await enroll_voiceprint(owner, VOICE_VECTOR, "Canary Owner", "canary-model")
    definition = resolve_predicate("likes")
    assert definition is not None
    fact = await assert_literal_fact(
        subject_entity_id=owner, definition=definition, value="zz-canary-taste"
    )
    turn = RecordedTurn(
        at=NOW,
        heard="zz-canary-heard",
        said="zz-canary-said",
        voice=TurnVerdict.VERIFIED,
        correlation_id=UUID("00000000-0000-0000-0000-0000000000cc"),
    )
    await conversation_record.append_turn(turn, owner_entity_id=owner, now=NOW)
    async with db.transaction() as conn:
        await document_store.insert_source(
            conn,
            source=document_store.NewSource(
                owner_entity_id=owner,
                title="Manual canario",
                file_sha256="a" * 64,
                format="md",
                level="normal",
                channel="admin_local",
                loaded_at=instant_text(NOW),
                loaded_by_entity_id=owner,
            ),
            sections=[document_store.NewSection(position=0, heading="", body="zz-canary-body")],
        )
    return Household(data=data, owner=owner, fact_id=fact.id)


def _copy(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database)
    connection.enable_load_extension(True)
    connection.load_extension(sqlite_vec.loadable_path())
    connection.enable_load_extension(False)
    return connection


def _count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608


def _biometric_counts(root: Path) -> dict[str, int]:
    with closing(_copy(root / "omnibot.db")) as connection:
        return {table: _count(connection, table) for table in _BIOMETRIC}


def _other_counts(database: Path) -> dict[str, int]:
    """Every table but the biometric ones (and sqlite-vec's shadow tables of the faces)."""
    with closing(_copy(database)) as connection:
        names = [
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        return {
            name: _count(connection, name)
            for name in names
            if not name.startswith(("vec_faces", "face_profiles", "voice_profiles"))
        }


def _pieces(vector: np.ndarray) -> list[bytes]:
    """Every 40-byte piece: a long blob is split across pages, so one piece could hide."""
    raw = vector.tobytes()
    return [raw[start : start + 40] for start in range(0, len(raw) - 39, 40)]


def _live_bytes(database: Path) -> bytes:
    wal = database.with_name(database.name + "-wal")
    return database.read_bytes() + (wal.read_bytes() if wal.exists() else b"")


async def _live_face_count() -> int:
    cursor = await db.get_conn().execute("SELECT count(*) FROM vec_faces")
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


async def test_the_snapshot_holds_no_face_and_no_voice(
    household: Household, tmp_path: Path
) -> None:
    # A face revoked before the backup: whatever it left behind must not travel either.
    revoked = await enroll_face(household.owner, REVOKED_FACE_VECTOR, "Canary Owner")
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM vec_faces WHERE rowid = ?", (revoked,))
        await conn.execute("DELETE FROM face_profiles WHERE id = ?", (revoked,))
    live = _live_bytes(household.data / "omnibot.db")
    assert FACE_VECTOR.tobytes()[100:140] in live
    assert VOICE_VECTOR.tobytes()[100:140] in live

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    raw = (staged.root / "omnibot.db").read_bytes()
    assert FACE_VECTOR.tobytes()[100:140] not in raw
    assert VOICE_VECTOR.tobytes()[100:140] not in raw
    for vector in (FACE_VECTOR, REVOKED_FACE_VECTOR, VOICE_VECTOR):
        assert [piece for piece in _pieces(vector) if piece in raw] == []
    # Bytes 18 and 19 of the header: 1 is a rollback journal, 2 is WAL (D-3 leaves WAL first).
    assert raw[18:20] == bytes((1, 1))
    assert _biometric_counts(staged.root) == dict.fromkeys(_BIOMETRIC, 0)
    # No sidecar stays beside the copy, where an older page could survive.
    assert sorted(path.name for path in staged.root.iterdir()) == ["manifest.json", "omnibot.db"]
    assert await _live_face_count() == 1  # the live database is untouched


async def test_the_snapshot_keeps_every_other_table_count(
    household: Household, tmp_path: Path
) -> None:
    live = _other_counts(household.data / "omnibot.db")
    assert live["literal_facts_v4"] == live["conversation_turns"] == live["document_sources"] == 1

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    assert _other_counts(staged.root / "omnibot.db") == live


async def test_the_manifest_says_what_was_copied(household: Household, tmp_path: Path) -> None:
    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    assert json.loads((staged.root / "manifest.json").read_text(encoding="utf-8")) == {
        "schema_version": db.latest_schema_version(),
        "taken_at": instant_text(NOW),
        "register_seq": 0,
    }


async def test_the_register_is_copied_after_the_database(
    household: Household, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy_into = db.copy_into

    async def copy_then_forget(target: sqlite3.Connection) -> None:
        await copy_into(target)
        await forget([Deletion(DeletionKind.LITERAL_FACT, household.fact_id)], now=NOW)

    monkeypatch.setattr(db, "copy_into", copy_then_forget)

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    [line] = (staged.root / "deletions.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["id"] == household.fact_id
    manifest = json.loads((staged.root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["register_seq"] == json.loads(line)["seq"] == 1
    # The database was taken before the deletion: the register carries it to the restore.
    assert _other_counts(staged.root / "omnibot.db")["literal_facts_v4"] == 1


async def test_the_copy_waits_for_an_open_write(household: Household, tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def half_done_write() -> None:
        async with db.transaction() as conn:
            await conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('zz-canary', '1', ?)",
                (instant_text(NOW),),
            )
            entered.set()
            await release.wait()
            raise RuntimeError("the write is abandoned")

    writing = asyncio.create_task(half_done_write())
    await entered.wait()
    staging = asyncio.create_task(stage_snapshot(tmp_path / "staging", now=NOW))
    await asyncio.sleep(0.3)
    assert not staging.done()
    release.set()

    with pytest.raises(RuntimeError):
        await writing
    staged = await asyncio.wait_for(staging, timeout=30)

    with closing(_copy(staged.root / "omnibot.db")) as connection:
        assert connection.execute("SELECT * FROM meta WHERE key = 'zz-canary'").fetchall() == []


async def test_an_older_schema_without_a_biometric_table_is_copied(
    household: Household, tmp_path: Path
) -> None:
    async with db.transaction() as conn:
        await conn.execute("DROP TABLE voice_profiles")
        await conn.execute("PRAGMA user_version = 7")

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    manifest = json.loads((staged.root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 7
    with closing(_copy(staged.root / "omnibot.db")) as connection:
        assert _count(connection, "vec_faces") == 0


async def test_a_leftover_staging_folder_is_replaced(household: Household, tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    (staging / "commissioning").mkdir(parents=True)
    (staging / "commissioning" / "stale.md").write_text("zz", encoding="utf-8")
    (staging / "deletions.jsonl").write_text("zz", encoding="utf-8")

    staged = await stage_snapshot(staging, now=NOW)

    assert sorted(path.name for path in staged.root.iterdir()) == ["manifest.json", "omnibot.db"]


async def test_the_commissioning_folder_is_copied(household: Household, tmp_path: Path) -> None:
    acta = household.data / "commissioning" / "acta.md"
    acta.parent.mkdir()
    acta.write_text("zz-canary-acta", encoding="utf-8")

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    copied = staged.root / "commissioning" / "acta.md"
    assert copied.read_text(encoding="utf-8") == "zz-canary-acta"


async def test_the_inbox_and_the_backups_are_not_in_the_paths(
    household: Household,
) -> None:
    documents = household.data / "documents"
    for folder in ("inbox", "originals", "queue"):
        (documents / folder).mkdir(parents=True)
    (household.data / "backups").mkdir()
    staging = staging_folder()

    staged = await stage_snapshot(staging, now=NOW)

    assert staging == household.data / "backups" / "staging" / "snapshot"
    assert staged.root == staging.resolve()
    assert staged.paths == (
        staged.root,
        (documents / "originals").resolve(),
        (documents / "queue").resolve(),
    )


async def test_without_documents_only_the_root_is_saved(
    household: Household, tmp_path: Path
) -> None:
    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    assert staged.paths == (staged.root,)


async def test_a_row_that_points_at_nothing_does_not_stop_the_backup(
    household: Household, tmp_path: Path
) -> None:
    with closing(sqlite3.connect(household.data / "omnibot.db", isolation_level=None)) as off:
        off.execute("UPDATE document_sources SET loaded_by_entity_id = 999999")  # foreign keys off

    staged = await stage_snapshot(tmp_path / "staging", now=NOW)

    assert (staged.root / "omnibot.db").is_file()


async def test_an_unreadable_register_leaves_no_staging_behind(
    household: Household, tmp_path: Path
) -> None:
    (household.data / "deletions.jsonl").write_text("not a line\n", encoding="utf-8")

    with pytest.raises(BackupError) as caught:
        await stage_snapshot(tmp_path / "staging", now=NOW)

    assert caught.value.reason is BackupFailure.UNHEALTHY
    assert not (tmp_path / "staging").exists()


async def test_a_copy_that_could_not_be_stripped_is_removed(
    household: Household, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot_strip(database: Path) -> int:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(snapshot_module, "_strip_biometrics", cannot_strip)

    with pytest.raises(BackupError) as caught:
        await stage_snapshot(tmp_path / "staging", now=NOW)

    assert caught.value.reason is BackupFailure.FAILED
    assert not (tmp_path / "staging").exists()


# ------------------------------------------------- a cancel, and a removal that does not work


def _hold_the_thread(
    monkeypatch: pytest.MonkeyPatch, step: str, *, then_fails: bool
) -> tuple[Callable[[], bool], Callable[[], None]]:
    """Stop one worker thread of the staging while it has a file of the copy open."""
    started, release = threading.Event(), threading.Event()
    real = getattr(snapshot_module, step)

    def held(first: Path, *rest: object) -> object:
        database = first if first.is_file() else first / "omnibot.db"
        with database.open("rb"):
            started.set()
            assert release.wait(30)
        if then_fails:
            raise sqlite3.OperationalError("disk full")
        return real(first, *rest)

    monkeypatch.setattr(snapshot_module, step, held)
    return lambda: started.wait(30), release.set


def _hold_the_online_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Callable[[], bool], Callable[[], None]]:
    started, release = threading.Event(), threading.Event()
    copy_into = db.copy_into

    async def held(target: sqlite3.Connection) -> None:
        await copy_into(target)
        started.set()
        assert await asyncio.to_thread(release.wait, 30)

    monkeypatch.setattr(db, "copy_into", held)
    return lambda: started.wait(30), release.set


@pytest.mark.parametrize(
    "step,then_fails",
    [
        ("copy_into", False),
        ("_strip_biometrics", False),
        ("_strip_biometrics", True),
        ("_add_the_files", False),
    ],
)
async def test_a_cancel_waits_for_the_worker_and_removes_the_copy(
    household: Household,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    then_fails: bool,
) -> None:
    if step == "copy_into":
        started, release = _hold_the_online_copy(monkeypatch)
    else:
        started, release = _hold_the_thread(monkeypatch, step, then_fails=then_fails)
    staging = tmp_path / "staging"
    task = asyncio.create_task(stage_snapshot(staging, now=NOW))
    assert await asyncio.to_thread(started)
    try:
        for _ in range(2):  # a second cancel must not give up on the worker either
            task.cancel()
            await asyncio.sleep(0.2)
            assert not task.done()
    finally:
        release()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert not staging.exists()


def _refusing_rmtree(times: int, tried: list[Path]) -> Callable[[Path], None]:
    real = shutil.rmtree

    def rmtree(folder: Path) -> None:
        tried.append(folder)
        if len(tried) <= times:
            raise PermissionError(13, "held by another program", str(folder))
        real(folder)

    return rmtree


async def test_a_removal_that_keeps_failing_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "zz-canary-staging"
    folder.mkdir()
    tried: list[Path] = []
    monkeypatch.setattr(workers.shutil, "rmtree", _refusing_rmtree(99, tried))
    monkeypatch.setattr(workers, "_REMOVAL_PAUSE_S", 0)

    assert await workers.remove_or_report(folder) is False

    assert len(tried) == 3
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.__dict__["event"] == "backup.staging_left"
    assert "PermissionError" in record.getMessage()
    assert "zz-canary" not in caplog.text
    assert record.exc_info is None


async def test_a_removal_that_works_on_a_later_try_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "staging"
    folder.mkdir()
    monkeypatch.setattr(workers.shutil, "rmtree", _refusing_rmtree(2, []))
    monkeypatch.setattr(workers, "_REMOVAL_PAUSE_S", 0)

    assert await workers.remove_or_report(folder) is True
    assert await workers.remove_or_report(folder) is False  # nothing there, nothing to report

    assert not folder.exists()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_a_worker_that_fails_without_a_cancel_raises_its_own_error() -> None:
    async def failing() -> None:
        raise LookupError("zz")

    with pytest.raises(LookupError):
        await workers.finish_despite_cancel(failing())
    assert await workers.finish_despite_cancel(asyncio.sleep(0, result=7)) == 7
