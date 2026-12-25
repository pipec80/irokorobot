"""A household to restore: what a restore test seeds, reads and compares (Plan 0097).

A temporary home with a database, documents, faces and voices; restic is the stand-in of
``tests.support.fake_restic``. Canaries only.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import sqlite3
from typing import TYPE_CHECKING
from uuid import UUID

import numpy as np
from server.backup import restore as engine, run
from server.memory import conversation_record, document_jobs, document_store
from server.memory.biometric_consent import grant_face_consent
from server.memory.conversation_types import RecordedTurn, TurnVerdict
from server.memory.data_export import gather_export
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import Deletion, forget
from server.memory.export_files import write_export
from server.memory.export_model import ExportScope, ExportScopeKind
from server.memory.predicate_registry import resolve_predicate
from server.memory.relational_v4 import assert_literal_fact
from server.memory.voice_consent import grant_voice_consent
from server.settings import settings
from server.timestamps import instant_text
from server.vision.faces import enroll_face
from server.voice.voiceprints import VOICEPRINT_DIM, enroll_voiceprint
import sqlite_vec

from server import db
from tests.support.backup_home import BackupHome, set_up_backup_home

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    import pytest

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
CANARY = "canario-olvidado-7Q2K"
KEPT = "canario-conservado-5M1P"
DOCUMENT = b"zz-canary-document " * 400
DOCUMENT_HASH = hashlib.sha256(DOCUMENT).hexdigest()
QUEUED_ID = 7


def unit_vector(dimension: int, seed: int) -> np.ndarray:
    values = np.random.default_rng(seed).standard_normal(dimension).astype(np.float32)
    unit: np.ndarray = (values / np.linalg.norm(values)).astype(np.float32)
    return unit


@dataclass(frozen=True)
class Household:
    home: BackupHome
    owner: int
    fact: int
    turn: int
    source: int

    @property
    def original(self) -> Path:
        return settings.documents_dir / "originals" / f"{DOCUMENT_HASH}.md"


async def _turn(owner: int, heard: str, number: int) -> None:
    await conversation_record.append_turn(
        RecordedTurn(
            at=NOW,
            heard=heard,
            said="zz-canary-said",
            voice=TurnVerdict.VERIFIED,
            correlation_id=UUID(int=number),
        ),
        owner_entity_id=owner,
        now=NOW,
    )


async def add_fact(owner: int, value: str) -> int:
    definition = resolve_predicate("likes")
    assert definition is not None
    fact = await assert_literal_fact(subject_entity_id=owner, definition=definition, value=value)
    return fact.id


async def add_source(owner: int, sha256: str) -> int:
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn,
            source=document_store.NewSource(
                owner_entity_id=owner,
                title="Manual canario",
                file_sha256=sha256,
                format="md",
                level="normal",
                channel="admin_local",
                loaded_at=instant_text(NOW),
                loaded_by_entity_id=owner,
            ),
            sections=[document_store.NewSection(position=0, heading="", body="zz-canary-body")],
        )


async def one_id(sql: str, *params: object) -> int:
    cursor = await db.get_conn().execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


async def queue_job(job_id: int, data: bytes) -> None:
    """A job waiting to be read, with its file in ``queue/<job_id>/`` as the intake leaves it."""
    async with db.transaction() as conn:
        given = await document_jobs.insert_job(
            conn,
            document_jobs.NewJob(
                file_sha256=hashlib.sha256(data).hexdigest(),
                file_name="nota-canaria.txt",
                format="txt",
                lane=document_jobs.Lane.LIGHT,
                suggested_level="normal",
                units_total=0,
            ),
        )
        await conn.execute("UPDATE document_jobs SET id = ? WHERE id = ?", (job_id, given))
    queued = settings.documents_dir / "queue" / str(job_id)
    queued.mkdir(parents=True)
    (queued / "original.txt").write_bytes(data)


async def populate(home: BackupHome) -> Household:
    """An owner with a face, a voice, two facts, two turns, a document and the alta's record."""
    owner = await upsert_entity(name="Canary Owner", type="person")
    await enroll_face(owner, unit_vector(512, 1), "Canary Owner")
    await enroll_voiceprint(owner, unit_vector(VOICEPRINT_DIM, 3), "Canary Owner", "canary-model")
    await grant_face_consent(owner)
    await grant_voice_consent(owner)
    await add_fact(owner, KEPT)
    fact = await add_fact(owner, f"{CANARY}-dato")
    await _turn(owner, f"{KEPT}-frase", 1)
    await _turn(owner, f"{CANARY}-frase", 2)
    turn = await one_id("SELECT id FROM conversation_turns WHERE heard = ?", f"{CANARY}-frase")
    source = await add_source(owner, DOCUMENT_HASH)
    originals = settings.documents_dir / "originals"
    originals.mkdir(parents=True)
    (originals / f"{DOCUMENT_HASH}.md").write_bytes(DOCUMENT)
    await queue_job(QUEUED_ID, b"zz-canary-queued")
    commissioning = settings.brain_db_path.parent / "commissioning"
    commissioning.mkdir()
    (commissioning / "acta-canary.md").write_text("zz-canary-acta", encoding="utf-8")
    return Household(home=home, owner=owner, fact=fact, turn=turn, source=source)


def temporary_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackupHome:
    home = set_up_backup_home(tmp_path, monkeypatch)
    monkeypatch.setattr(run, "_one_run", asyncio.Lock())  # bound to this test's loop
    return home


@asynccontextmanager
async def opened_household(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Household]:
    """The populated home with its database open, as the running server leaves it."""
    home = temporary_home(tmp_path, monkeypatch)
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await populate(home)
    finally:
        await db.close_db()
        db._conn = None


async def back_up() -> str:
    await db.open_db()
    return await run.run_backup(now=NOW, create_repository=True)


async def restore(snapshot: str = "latest", actor: str = "canario") -> engine.RestoreReport:
    """The whole restore as the command runs it, with the server stopped."""
    await db.close_db()
    async with engine.restore_session():
        prepared = await engine.prepare_restore(snapshot, now=LATER)
        return await engine.apply_restore(prepared, actor_label=actor, now=LATER)


async def forget_for_good(*deletions: Deletion) -> None:
    await db.open_db()
    await forget(list(deletions), now=NOW)


async def everything_the_export_says(household: Household, folder: Path) -> str:
    await db.open_db()
    document = await gather_export(
        ExportScope(kind=ExportScopeKind.ALL),
        owner_entity_id=household.owner,
        now=instant_text(LATER),
    )
    write_export(document, folder)
    return "".join(path.read_text(encoding="utf-8") for path in sorted(folder.iterdir()))


def database_bytes() -> bytes:
    database = settings.brain_db_path
    found = (database.with_name(database.name + suffix) for suffix in ("", "-wal", "-shm"))
    return b"".join(path.read_bytes() for path in found if path.exists())


def tree(*folders: Path) -> dict[str, bytes | None]:
    """Every file and folder below ``folders``, with the bytes of each file.

    The lock of backups and restores is not data: SQLite writes beside it while it is held.
    """
    return {
        str(path): None if path.is_dir() else path.read_bytes()
        for folder in folders
        for path in sorted(folder.rglob("*"))
        if not path.name.startswith("backup.lock")
    }


def data_tree() -> dict[str, bytes | None]:
    """The data folder and the documents folder, wherever they are."""
    return tree(settings.brain_db_path.parent, settings.documents_dir)


def restoring() -> Path:
    return settings.brain_db_path.parent / "backups" / "restoring"


def without_fetched() -> dict[str, bytes | None]:
    """Everything but the fetched copy, which is there only while a restore is held."""
    fetched = str(restoring())
    return {path: data for path, data in data_tree().items() if not path.startswith(fetched)}


def count_rows(table: str) -> int:
    with closing(sqlite3.connect(settings.brain_db_path)) as connection:
        connection.enable_load_extension(True)
        connection.load_extension(sqlite_vec.loadable_path())
        return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608
