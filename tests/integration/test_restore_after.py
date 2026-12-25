"""What a restore leaves behind: ids, documents, approvals and a second restore (Plan 0097).

The real engine over a temporary home; only restic is a stand-in. Canaries only.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import shutil
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from server.backup import restore as engine, restore_moves, run
from server.exceptions import BackupError, BackupFailure
from server.idle_gate import IdleGate
from server.memory import (
    deletion_register,
    document_jobs,
    document_queue,
    document_queue_store,
)
from server.memory.deletion_register import Deletion, DeletionKind
from server.memory.document_originals import ORIGINALS_DIR
from server.settings import settings

from server import db
from tests.integration import test_document_queue as queue_tests
from tests.integration.test_document_originals import _approved
from tests.support.restore_home import (
    DOCUMENT,
    DOCUMENT_HASH,
    KEPT,
    NOW,
    QUEUED_ID,
    Household,
    add_fact,
    add_source,
    back_up,
    count_rows,
    forget_for_good,
    one_id,
    opened_household,
    restore,
    restoring,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path

pytestmark = pytest.mark.integration

_GAP = 1_000_000


@pytest.fixture
async def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Household]:
    async with opened_household(tmp_path, monkeypatch) as seeded:
        yield seeded


async def _values() -> set[str]:
    cursor = await db.get_conn().execute("SELECT value_text FROM literal_facts_v4")
    rows = await cursor.fetchall()
    await cursor.close()
    return {str(row[0]) for row in rows}


def _sequences() -> dict[str, int]:
    """``sqlite_sequence`` of the closed database."""
    with closing(sqlite3.connect(settings.brain_db_path)) as connection:
        return dict(connection.execute("SELECT name, seq FROM sqlite_sequence").fetchall())


def _set_sequences(value: int) -> None:
    with closing(sqlite3.connect(settings.brain_db_path, isolation_level=None)) as connection:
        connection.execute("UPDATE sqlite_sequence SET seq = ?", (value,))


# --- an id is never handed out twice --------------------------------------------------------------


async def test_every_table_the_register_names_never_reuses_an_id(household: Household) -> None:
    assert set(deletion_register.DELETED_TABLES) == set(DeletionKind)
    for table in set(deletion_register.DELETED_TABLES.values()):
        cursor = await db.get_conn().execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None, table
        assert "AUTOINCREMENT" in str(row[0]), table


async def test_a_later_restore_deletes_no_fact_nobody_forgot(household: Household) -> None:
    first = await back_up()
    await db.open_db()
    early = await add_fact(household.owner, "zz-canary-A")
    second = await back_up()

    await restore(first)
    await db.open_db()
    late = await add_fact(household.owner, "zz-canary-B")
    assert late > early
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, late))
    await restore(second)

    await db.open_db()
    assert "zz-canary-A" in await _values()
    assert "zz-canary-B" not in await _values()


async def test_a_later_restore_deletes_no_document_nobody_forgot(household: Household) -> None:
    first = await back_up()
    await db.open_db()
    early = await add_source(household.owner, hashlib.sha256(b"zz-canary-A").hexdigest())
    second = await back_up()

    await restore(first)
    await db.open_db()
    late = await add_source(household.owner, hashlib.sha256(b"zz-canary-B").hexdigest())
    await forget_for_good(Deletion(DeletionKind.DOCUMENT, late))
    await restore(second)

    await db.open_db()
    assert await one_id("SELECT count(*) FROM document_sources WHERE id = ?", early) == 1


async def test_the_next_ids_are_above_both_timelines(household: Household) -> None:
    gone = await add_fact(household.owner, "zz-canary-gone")
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, gone))  # a register is kept here
    await back_up()
    await db.open_db()
    # After the backup: ids in a table that already had rows, and in one that had none.
    await add_fact(household.owner, "zz-canary-after")
    await db.close_db()
    with closing(sqlite3.connect(settings.brain_db_path, isolation_level=None)) as connection:
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'pending_topics'")
        connection.execute("INSERT INTO sqlite_sequence VALUES ('pending_topics', 41)")
    before = _sequences()

    await restore()

    after = _sequences()
    assert {name: after.get(name, 0) >= seq for name, seq in before.items()} == dict.fromkeys(
        before, True
    )
    assert after["literal_facts_v4"] < _GAP  # both histories are known: no gap


async def test_the_register_alone_raises_the_ids(household: Household) -> None:
    await back_up()
    await db.open_db()
    late = await add_fact(household.owner, "zz-canary-late")
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, late))
    await db.close_db()
    _set_sequences(0)  # the set-aside database knows less than the register

    await restore()

    await db.open_db()
    assert await add_fact(household.owner, "zz-canary-new") > late


@pytest.mark.parametrize("damage", ["unreadable", "missing", "lost disk", "no sequences"])
async def test_a_database_that_cannot_be_read_leaves_a_gap(
    household: Household, damage: str
) -> None:
    await back_up()
    await db.close_db()
    if damage == "unreadable":
        settings.brain_db_path.write_bytes(b"zz-damaged")
    elif damage == "missing":
        settings.brain_db_path.unlink()
    elif damage == "lost disk":
        shutil.rmtree(settings.brain_db_path.parent)
    else:
        settings.brain_db_path.write_bytes(b"")

    await restore()

    await db.open_db()
    assert await add_fact(household.owner, "zz-canary-new") > _GAP
    sequences = _sequences()
    assert all(sequences[table] >= _GAP for table in deletion_register.DELETED_TABLES.values())


async def test_an_empty_database_made_after_a_lost_disk_still_leaves_a_gap(
    household: Household,
) -> None:
    first = await back_up()
    await db.open_db()
    await add_fact(household.owner, "zz-canary-A")
    second = await back_up()
    await db.close_db()
    shutil.rmtree(settings.brain_db_path.parent)
    await db.open_db()
    await db.run_migrations()  # what setup-personal or a server start leaves behind

    await restore(first)
    await db.open_db()
    late = await add_fact(household.owner, "zz-canary-B")
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, late))
    await restore(second)

    await db.open_db()
    assert late > _GAP
    assert "zz-canary-A" in await _values()
    assert "zz-canary-B" not in await _values()


@pytest.mark.parametrize("where", ["the previous database", "the register"])
async def test_an_impossible_count_is_not_believed(household: Household, where: str) -> None:
    await back_up()
    await db.open_db()
    if where == "the register":
        await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, 2**63 - 1))
    await db.close_db()
    if where == "the previous database":
        with closing(sqlite3.connect(settings.brain_db_path, isolation_level=None)) as connection:
            connection.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'literal_facts_v4'", (2**63 - 1,)
            )

    await restore()

    await db.open_db()
    assert _GAP < await add_fact(household.owner, "zz-canary-new") < 2**53


async def test_the_last_writes_of_the_log_count_and_are_not_touched(household: Household) -> None:
    await back_up()
    await db.close_db()
    database = settings.brain_db_path
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("UPDATE sqlite_sequence SET seq = 500 WHERE name = 'literal_facts_v4'")
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    log = database.with_name(database.name + "-wal")
    before = database.read_bytes(), log.read_bytes()
    assert before[1]

    report = await restore()

    [aside] = report.aside
    assert ((aside / database.name).read_bytes(), (aside / log.name).read_bytes()) == before
    await db.open_db()
    assert await add_fact(household.owner, "zz-canary-new") > 500


# --- an original whose row is not there -----------------------------------------------------------

_LATE = b"zz-canary-late-document " * 50
_LATE_HASH = hashlib.sha256(_LATE).hexdigest()


async def test_a_document_stored_between_the_copy_and_the_save_does_not_return(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = settings.documents_dir
    save = run.restic.save
    stored: list[int] = []

    async def store_then_save(*args: object, **kwargs: object) -> object:
        stored.append(await add_source(household.owner, _LATE_HASH))
        (documents / ORIGINALS_DIR / f"{_LATE_HASH}.md").write_bytes(_LATE)
        (documents / ORIGINALS_DIR / f".{_LATE_HASH}.tmp").write_bytes(_LATE)
        (documents / "queue" / "9").mkdir()
        (documents / "queue" / "9" / "original.md").write_bytes(_LATE)
        (documents / "queue" / ".staging-0f0f.md").write_bytes(_LATE)
        (documents / "queue" / f".reread-{_LATE_HASH}").write_bytes(_LATE)
        return await save(*args, **kwargs)  # type: ignore[arg-type]  # passed through untouched

    with monkeypatch.context() as patch:
        patch.setattr(run.restic, "save", store_then_save)
        await back_up()
    await forget_for_good(Deletion(DeletionKind.DOCUMENT, stored[0]))

    report = await restore()

    left = [path for path in documents.rglob("*") if path.is_file() and path.read_bytes() == _LATE]
    assert left == []
    assert report.unrecorded == 3  # the original, the queued file and the staged one; no copies
    assert not (documents / "queue" / "9").exists()
    assert (documents / ORIGINALS_DIR / f"{DOCUMENT_HASH}.md").read_bytes() == DOCUMENT
    assert (documents / "queue" / str(QUEUED_ID) / "original.txt").is_file()
    [aside] = report.aside
    assert (aside / "documents" / "queue" / "9" / "original.md").is_file()  # never touched


async def test_a_document_deleted_after_the_backup_is_not_counted_as_unrecorded(
    household: Household,
) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.DOCUMENT, household.source))

    report = await restore()

    assert report.unrecorded == 0
    assert not (settings.documents_dir / ORIGINALS_DIR / f"{DOCUMENT_HASH}.md").exists()


# --- what stops a restore and what is only to be reviewed -----------------------------------------


def _write_past_the_checks(database: Path, statement: str) -> None:
    """A write no code of ours makes: foreign keys off, as a hand on the file has them."""
    with closing(sqlite3.connect(database, isolation_level=None)) as connection:
        connection.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE entities SET created_at = '2026-01-01'",
        "UPDATE document_sources SET loaded_by_entity_id = 999999",
    ],
    ids=["a time outside the format", "a row that points at nothing"],
)
async def test_a_detail_to_review_does_not_stop_the_restore_of_a_lost_disk(
    household: Household, statement: str
) -> None:
    await db.close_db()
    _write_past_the_checks(settings.brain_db_path, statement)
    await back_up()
    await db.close_db()
    shutil.rmtree(settings.brain_db_path.parent)

    report = await restore()

    assert report.to_review is True
    assert count_rows("entities") >= 1


# --- an approval does not survive a restore -------------------------------------------------------


@pytest.fixture
async def world(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[queue_tests._World]:
    """The queue's worker over the household, with stand-ins for the models."""
    gate = IdleGate(queue_tests._QUIET)
    gate.started(queue_tests._START)
    owner = AsyncMock(return_value=household.owner)
    monkeypatch.setattr(settings, "household_timezone", "America/Santiago")
    monkeypatch.setattr(settings, "document_queue_window", "01:00-06:00")
    monkeypatch.setattr(settings, "document_queue_pause_s", 5.0)
    monkeypatch.setattr(settings, "document_queue_poll_s", 10.0)
    monkeypatch.setattr(settings, "document_queue_min_free_mb", 500)
    monkeypatch.setattr(settings, "document_queue_batch_pages", queue_tests._BATCH)
    monkeypatch.setattr(document_queue, "idle_gate", gate)
    monkeypatch.setattr(document_queue, "intake_once", AsyncMock(return_value=None))
    monkeypatch.setattr(document_queue, "available_ram_mb", lambda: 8000)
    monkeypatch.setattr(document_queue, "get_ready_owner", owner)
    monkeypatch.setattr(document_queue_store, "get_ready_owner", owner)
    monkeypatch.setattr(document_queue, "_state", document_queue._State())
    async with db.transaction() as conn:  # the household's own waiting job stays out of the way
        await conn.execute("DELETE FROM document_jobs")
        # An open conversation would keep the worker still.
        await conn.execute(
            "UPDATE conversation_records SET closed_at = started_at, expires_at = started_at"
        )
    client = httpx.AsyncClient(transport=httpx.MockTransport(queue_tests._ollama_down))
    try:
        yield queue_tests._World(
            root=settings.documents_dir,
            gate=gate,
            intake=AsyncMock(),
            transcribe=queue_tests._Hearer(),
            http_client=client,
        )
    finally:
        await document_queue.stop_queue()
        await client.aclose()


async def _rows(sql: str) -> Sequence[tuple[object, ...]]:
    cursor = await db.get_conn().execute(sql)
    rows = await cursor.fetchall()
    await cursor.close()
    return [tuple(row) for row in rows]


async def test_what_was_approved_waits_for_the_owner_again(
    household: Household, world: queue_tests._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    await back_up()  # the approval is in the backup, the store is not
    await db.open_db()
    await queue_tests._tick(world, queue_tests._DAY)
    [(source,)] = await _rows(
        f"SELECT id FROM document_sources WHERE id <> {household.source}"  # noqa: S608
    )
    await forget_for_good(Deletion(DeletionKind.DOCUMENT, int(str(source))))

    report = await restore()
    monkeypatch.setattr(document_queue, "_state", document_queue._State())  # a new process
    await db.open_db()
    await queue_tests._tick(world, queue_tests._DAY)

    assert report.reapproval == 1
    assert count_rows("document_sources") == 1  # the household's own
    assert await _rows(
        f"SELECT state, title, level FROM document_jobs WHERE id = {job_id}"  # noqa: S608
    ) == [("read", None, None)]


async def test_a_job_that_already_stored_its_source_stays_approved(household: Household) -> None:
    async with db.transaction() as conn:
        await conn.execute(
            "UPDATE document_jobs SET state = 'approved', title = 'Nota', level = 'normal', "
            "stored_source_id = ? WHERE id = ?",
            (household.source, QUEUED_ID),
        )
        assert await document_jobs.return_approved_to_review(conn) == 0


# --- more cases ------------------------------------------------------------------------------------


async def test_the_same_snapshot_restores_twice(household: Household) -> None:
    snapshot = await back_up()

    first = await restore(snapshot)
    second = await restore(snapshot)

    [one], [two] = first.aside, second.aside
    assert one != two
    assert (one / "omnibot.db").is_file()
    assert (two / "omnibot.db").is_file()
    await db.open_db()
    assert KEPT in await _values()
    assert household.original.read_bytes() == DOCUMENT


async def test_a_register_with_a_half_written_last_line(household: Household) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await db.close_db()
    register = deletion_register.register_path()
    register.write_bytes(register.read_bytes() + b'{"seq":99,"kind":"litera')

    await restore()

    await db.open_db()
    assert len(await _values()) == 1


async def test_every_folder_written_is_on_disk_before_the_restore_ends(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    done: list[object] = []
    forget = restore_moves._forget_progress

    def forgetting() -> None:
        done.append("forgotten")
        forget()

    monkeypatch.setattr(restore_moves, "_sync_folder", done.append)
    monkeypatch.setattr(restore_moves, "_forget_progress", forgetting)

    await restore()

    data = settings.brain_db_path.parent.resolve()
    documents = settings.documents_dir.resolve()
    before_the_end = done[: done.index("forgotten")]
    for folder in (
        data,
        data / "commissioning",
        documents,
        documents / ORIGINALS_DIR,
        documents / "queue",
        documents / "queue" / str(QUEUED_ID),
    ):
        assert folder in before_the_end, folder


# --- a manifest that is no manifest ---------------------------------------------------------------


def _manifest_text(taken_at: str, *, padding: int = 0) -> str:
    """A manifest that agrees with the snapshot's database and register in all but what is tried."""
    content = {
        "schema_version": db.latest_schema_version(),
        "register_seq": 0,
        "taken_at": taken_at,
    }
    return json.dumps(content) + " " * padding


@pytest.mark.parametrize(
    "content",
    [
        "[" * 30_000 + "]" * 30_000,
        _manifest_text("0001-01-01T00:00:00+14:00"),
        _manifest_text("9999-12-31T23:59:59-14:00"),
        _manifest_text("2026-12-24T10:00:00+00:00", padding=70_000),
    ],
    ids=["nested", "before the calendar", "after the calendar", "too large"],
)
async def test_a_manifest_that_cannot_be_one_is_refused(household: Household, content: str) -> None:
    await back_up()
    [manifest] = household.home.repository.rglob("manifest.json")
    manifest.write_text(content, encoding="utf-8")
    await db.close_db()

    async with engine.restore_session():
        with pytest.raises(BackupError) as refused:
            await engine.prepare_restore("latest", now=NOW)

    assert refused.value.reason is BackupFailure.FAILED
    assert not restoring().exists()
