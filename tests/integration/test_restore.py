"""A restore does not bring back what was forgotten, and a failed one changes nothing (Plan 0097).

A temporary home with a database, documents, faces and voices; restic is the stand-in of
``tests.support.fake_restic``, which copies the paths it is given and restores them under their
full path. Canaries only.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import timedelta
import json
import logging
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import stat
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest
from server.backup import job, restic, restore as engine, restore_database, restore_moves, run
from server.backup.lock import backup_lock, lock_file
from server.exceptions import BackupError, BackupFailure, BrainMemoryError
from server.memory import deletion_register
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    list_admin_operations,
)
from server.memory.biometric_consent import grant_face_consent, has_active_face_consent
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import Deletion, DeletionKind, forget
from server.memory.voice_consent import grant_voice_consent, has_active_voice_consent
from server.settings import settings
from server.vision.faces import enroll_face
from server.voice.voiceprints import VOICEPRINT_DIM, enroll_voiceprint

from server import db
from tests.support.backup_home import make_database
from tests.support.restore_home import (
    CANARY,
    DOCUMENT,
    DOCUMENT_HASH,
    KEPT,
    LATER,
    NOW,
    Household,
    add_fact,
    back_up,
    count_rows,
    data_tree,
    database_bytes,
    everything_the_export_says,
    forget_for_good,
    one_id,
    opened_household,
    populate,
    restore,
    restoring,
    temporary_home,
    unit_vector,
    without_fetched,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.integration

_BIOMETRIC = ("face_profiles", "vec_faces", "voice_profiles")


@pytest.fixture
async def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Household]:
    async with opened_household(tmp_path, monkeypatch) as seeded:
        yield seeded


# --- what comes back, and what does not -----------------------------------------------------------


async def test_what_was_forgotten_after_the_backup_does_not_return(
    household: Household, tmp_path: Path
) -> None:
    snapshot = await back_up()
    await forget_for_good(
        Deletion(DeletionKind.LITERAL_FACT, household.fact),
        Deletion(DeletionKind.TURN, household.turn),
    )

    await restore(snapshot)

    assert CANARY not in await everything_the_export_says(household, tmp_path / "export")
    await db.close_db()
    assert CANARY.encode() not in database_bytes()
    assert KEPT.encode() in database_bytes()


async def test_a_document_deleted_after_the_backup_leaves_no_original(
    household: Household,
) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.DOCUMENT, household.source))
    assert not household.original.exists()

    report = await restore()

    assert not household.original.exists()
    assert list(settings.documents_dir.rglob(f"{DOCUMENT_HASH}*")) == []
    assert count_rows("document_sources") == 0
    assert count_rows("document_sections") == 0
    [aside] = report.aside
    assert aside.parent == settings.brain_db_path.parent.resolve() / "backups"
    assert aside.name.startswith("before-restore-")
    assert not restoring().exists()
    assert not restore_moves.pending()


async def test_what_was_kept_before_the_backup_is_back(household: Household) -> None:
    await back_up()
    # Lost since the backup, without being forgotten: the database and the documents are damaged.
    await db.close_db()
    settings.brain_db_path.write_bytes(b"zz-damaged")
    shutil.rmtree(settings.documents_dir)
    shutil.rmtree(settings.brain_db_path.parent / "commissioning")

    report = await restore()

    assert KEPT.encode() in database_bytes()
    assert count_rows("literal_facts_v4") == 2
    assert household.original.read_bytes() == DOCUMENT
    assert (settings.documents_dir / "queue" / "7" / "original.txt").is_file()
    assert (settings.brain_db_path.parent / "commissioning" / "acta-canary.md").is_file()
    [aside] = report.aside
    assert (aside / "omnibot.db").read_bytes() == b"zz-damaged"


async def test_what_was_in_place_is_kept_aside_with_the_faces(household: Household) -> None:
    await back_up()
    await db.close_db()
    before = settings.brain_db_path.read_bytes()

    report = await restore()

    [aside] = report.aside
    assert (aside / "omnibot.db").read_bytes() == before
    assert (aside / "documents" / "originals" / household.original.name).read_bytes() == DOCUMENT
    assert (aside / "commissioning" / "acta-canary.md").is_file()
    assert unit_vector(512, 1).tobytes()[100:140] in before
    assert unit_vector(512, 1).tobytes()[100:140] not in database_bytes()


async def test_the_owner_must_enrol_again(household: Household) -> None:
    await back_up()

    await restore()

    assert [count_rows(table) for table in _BIOMETRIC] == [0, 0, 0]
    await db.open_db()
    assert await has_active_face_consent(household.owner)
    assert await has_active_voice_consent(household.owner)
    # Enrolling again, as the enrolment routes do, works on a consent that stayed granted.
    await enroll_face(household.owner, unit_vector(512, 1), "Canary Owner")
    await grant_face_consent(household.owner)
    await enroll_voiceprint(
        household.owner, unit_vector(VOICEPRINT_DIM, 3), "Canary Owner", "canary-model"
    )
    await grant_voice_consent(household.owner)


async def test_a_lost_disk(household: Household) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await back_up()
    await db.close_db()
    shutil.rmtree(settings.brain_db_path.parent)

    report = await restore()

    assert report.aside == ()
    assert not (settings.brain_db_path.parent / "backups" / "restoring").exists()
    assert KEPT.encode() in database_bytes()
    assert household.original.read_bytes() == DOCUMENT
    assert deletion_register.register_path().is_file()


async def test_the_prompt_has_the_date_and_counts(household: Household) -> None:
    await back_up()
    await forget_for_good(
        Deletion(DeletionKind.LITERAL_FACT, household.fact),
        Deletion(DeletionKind.TURN, household.turn),
    )
    await db.close_db()

    async with engine.restore_session():
        prepared = await engine.prepare_restore("latest", now=NOW + timedelta(days=4, hours=1))

    assert prepared.taken_at == NOW
    assert prepared.age_days == 4
    assert (prepared.documents, prepared.queued, prepared.deletions_to_reapply) == (1, 1, 2)
    assert not prepared.register_from_backup
    assert not restoring().exists()


async def test_an_older_schema_is_migrated_before_the_register_is_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = temporary_home(tmp_path, monkeypatch)
    await make_database(monkeypatch, version=26)
    db._conn = None
    await db.open_db()
    try:
        owner = await upsert_entity(name="Canary Owner", type="person")
        fact = await add_fact(owner, f"{CANARY}-dato")
        await run.run_backup(now=NOW, create_repository=True)
        await forget([Deletion(DeletionKind.LITERAL_FACT, fact)], now=NOW)
        await db.close_db()
        versions: list[int] = []
        replay = restore_database.replay_register

        async def spy() -> int:
            versions.append(await one_id("PRAGMA user_version"))
            return await replay()

        monkeypatch.setattr(restore_database, "replay_register", spy)

        await restore()

        assert versions == [db.latest_schema_version()]
        assert CANARY.encode() not in database_bytes()
        # The server's start then needs no backup before a migration: there is none left.
        calls = len(home.fake.calls())
        await db.open_db()
        await job.backup_before_migration(now=LATER)
        assert len(home.fake.calls()) == calls
    finally:
        await db.close_db()


async def test_a_restore_is_audited_without_a_value(household: Household) -> None:
    await back_up()

    await restore()

    await db.open_db()
    [row] = await list_admin_operations()
    assert (row.operation, row.target_kind, row.field_id) == (
        AdminOperationKind.CHANGE,
        TargetKind.HOUSEHOLD_DATA,
        "restore",
    )
    assert (row.actor_label, row.actor_role) == ("canario", AdminActorRole.BUILDER)
    assert (row.outcome, row.reason) == (AdminOutcomeStatus.APPLIED, None)
    assert row.target_entity_id is None


async def test_a_bad_actor_label_is_refused_before_anything_moves(household: Household) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()

    with pytest.raises(ValueError, match="actor label"):
        await restore(actor="x" * 81)

    assert data_tree() == before


async def test_a_backup_from_another_machine_lands_where_this_one_keeps_things(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = temporary_home(tmp_path, monkeypatch)
    # The old machine kept its documents apart, below folders with the very names that are saved.
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "queue" / "originals" / "papeles")
    db._conn = None
    await db.open_db()
    try:
        await db.run_migrations()
        await populate(home)
        await run.run_backup(now=NOW, create_repository=True)
        await db.close_db()
        monkeypatch.setattr(settings, "brain_db_path", tmp_path / "nuevo" / "cerebro.db")
        monkeypatch.setattr(settings, "documents_dir", tmp_path / "nuevo" / "papeles")

        await restore()

        documents = settings.documents_dir
        assert (documents / "originals" / f"{DOCUMENT_HASH}.md").read_bytes() == DOCUMENT
        assert (documents / "queue" / "7" / "original.txt").is_file()
        assert sorted(path.name for path in documents.iterdir()) == ["originals", "queue"]
        assert KEPT.encode() in database_bytes()
        assert (tmp_path / "nuevo" / "commissioning" / "acta-canary.md").is_file()
    finally:
        await db.close_db()


async def test_documents_on_another_volume_are_set_aside_beside_themselves(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    monkeypatch.setattr(restore_moves, "_same_volume", lambda *_: False)

    report = await restore()

    data_aside, documents_aside = report.aside
    assert documents_aside.parent == settings.documents_dir.resolve()
    assert documents_aside.name == data_aside.name
    assert (documents_aside / "originals" / household.original.name).read_bytes() == DOCUMENT
    assert household.original.read_bytes() == DOCUMENT


# --- the register (D-6) ---------------------------------------------------------------------------


def _shorten(register: Path) -> None:
    lines = register.read_bytes().splitlines(keepends=True)
    register.write_bytes(b"".join(lines[:-1]))


def _rewrite(register: Path) -> None:
    lines = register.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["id"] += 1
    lines[0] = json.dumps(first, separators=(",", ":"))
    register.write_bytes(("\n".join(lines) + "\n").encode())


def _garble(register: Path) -> None:
    register.write_bytes(b"zz-not-a-line\n" + register.read_bytes())


@pytest.mark.parametrize("spoil", [_shorten, _rewrite, _garble])
async def test_a_shorter_or_different_live_register_changes_nothing(
    household: Household, spoil: Callable[[Path], None]
) -> None:
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await back_up()
    await db.close_db()
    spoil(deletion_register.register_path())
    before = data_tree()

    with pytest.raises(BackupError) as refused:
        await restore()

    assert refused.value.reason is BackupFailure.REGISTER_CONFLICT
    assert data_tree() == before


async def test_a_missing_live_register_is_replaced_by_the_saved_one(
    household: Household,
) -> None:
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await back_up()
    await db.close_db()
    register = deletion_register.register_path()
    saved = register.read_bytes()
    register.unlink()

    await restore()

    assert register.read_bytes() == saved


# --- a failure leaves everything as it was --------------------------------------------------------


def _fail_with(error: BaseException) -> Callable[..., object]:
    async def fail(*args: object, **kwargs: object) -> object:
        raise error

    return fail


def _after_the_move_aside(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("zz-canary-disk-full")

    monkeypatch.setattr(engine, "_copy_in", fail)


def _after_the_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = db.open_db

    async def open_then_fail(**kwargs: bool) -> None:
        monkeypatch.setattr(db, "open_db", opened)
        raise BrainMemoryError("zz-canary")

    monkeypatch.setattr(db, "open_db", open_then_fail)


def _on_the_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "run_migrations", _fail_with(BrainMemoryError("zz-canary")))


def _on_the_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        restore_database, "replay_register", _fail_with(BrainMemoryError("zz-canary"))
    )


def _on_an_unhealthy_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_database, "health_damaged", lambda _: True)


def _on_the_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        engine, "record_admin_operation", _fail_with(sqlite3.OperationalError("zz"))
    )


def _on_a_refused_move(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows refuses to rename what another program holds open."""
    rename = restore_moves._rename
    seen: list[Path] = []

    def refuse(source: Path, target: Path) -> None:
        seen.append(source)
        if len(seen) == 2:
            raise PermissionError("zz-canary-held-open")
        rename(source, target)

    monkeypatch.setattr(restore_moves, "_rename", refuse)


@pytest.mark.parametrize(
    "break_at, reason",
    [
        (_after_the_move_aside, BackupFailure.FAILED),
        (_after_the_copy, BackupFailure.FAILED),
        (_on_the_migration, BackupFailure.FAILED),
        (_on_the_replay, BackupFailure.FAILED),
        (_on_an_unhealthy_report, BackupFailure.UNHEALTHY),
        (_on_the_audit, BackupFailure.FAILED),
        (_on_a_refused_move, BackupFailure.FAILED),
    ],
)
@pytest.mark.parametrize("live_register", ["present", "missing"])
async def test_a_failure_at_each_step_puts_everything_back(
    household: Household,
    monkeypatch: pytest.MonkeyPatch,
    break_at: Callable[[pytest.MonkeyPatch], None],
    reason: BackupFailure,
    live_register: str,
) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await db.close_db()
    if live_register == "missing":
        deletion_register.register_path().unlink()
    before = data_tree()
    break_at(monkeypatch)

    with pytest.raises(BackupError) as failed:
        await restore()

    assert failed.value.reason is reason
    assert data_tree() == before
    assert not db.is_open()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to move an open file")
async def test_a_file_held_open_refuses_the_move_and_nothing_changes(
    household: Household,
) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()

    with household.original.open("rb"), pytest.raises(BackupError):
        await restore()

    assert data_tree() == before


async def test_a_cancelled_restore_puts_everything_back(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()
    monkeypatch.setattr(db, "run_migrations", _fail_with(asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await restore()

    assert data_tree() == before


# --- a cut, at any point, is undone by the next run -----------------------------------------------


class _Cut(BaseException):
    """The process dies here: nothing that would run afterwards runs."""


class _Scissors:
    """Cuts at the ``at``-th step that changes the disk, counting from 0."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, at: int) -> None:
        self.left = at
        for module, name in (
            (restore_moves, "_rename"),
            (restore_moves, "_write"),
            (restore_moves, "_remove"),
            (engine, "_copy_file"),
            (restore_moves, "_forget_progress"),
        ):
            monkeypatch.setattr(module, name, self._guard(name, getattr(module, name)))

    def _guard(self, name: str, step: Callable[..., object]) -> Callable[..., object]:
        def cut_or_run(*args: object) -> object:
            if self.left == 0:
                if name == "_copy_file":  # a copy cut in the middle leaves half a file
                    source, target = (Path(str(path)) for path in args)
                    target.write_bytes(source.read_bytes()[:100])
                self.left = -1
                raise _Cut
            self.left -= 1
            return step(*args)

        return cut_or_run


async def _nothing() -> None:
    """Stands for what never runs after the process died."""


async def _cut_restore(
    prepared: engine.PreparedRestore, monkeypatch: pytest.MonkeyPatch, *, at: int
) -> bool:
    """Run the restore and cut it at step ``at``; whether it was cut."""
    with monkeypatch.context() as patch:
        _Scissors(patch, at=at)
        patch.setattr(engine, "_put_back", _nothing)
        try:
            await engine.apply_restore(prepared, actor_label="canario", now=LATER)
        except _Cut:
            await db.close_db()  # the dead process holds no file
            return True
    return False


@pytest.mark.parametrize("same_volume", [True, False])
@pytest.mark.parametrize("live_register", ["present", "missing"])
async def test_a_cut_restore_is_undone_by_the_next_run(
    household: Household,
    monkeypatch: pytest.MonkeyPatch,
    same_volume: bool,
    live_register: str,
) -> None:
    await back_up()
    await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))
    await db.close_db()
    if live_register == "missing":
        deletion_register.register_path().unlink()
    monkeypatch.setattr(restore_moves, "_same_volume", lambda *_: same_volume)
    before = data_tree()
    cuts = 0
    async with engine.restore_session():
        while True:
            prepared = await engine.prepare_restore("latest", now=LATER)
            if not await _cut_restore(prepared, monkeypatch, at=cuts):
                break
            await engine.undo_cut_restore()
            assert without_fetched() == before, f"cut at step {cuts}"
            cuts += 1

    # Two writes of the progress file, four moves, four copies and the commit, at least.
    assert cuts >= 11
    assert not restore_moves.pending()


@pytest.mark.parametrize("first_cut", ["moving", "copying", "after_the_database"])
async def test_an_undo_that_is_cut_is_finished_by_the_next_run(
    household: Household, monkeypatch: pytest.MonkeyPatch, first_cut: str
) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()
    cuts = 0
    async with engine.restore_session():
        while True:
            prepared = await engine.prepare_restore("latest", now=LATER)
            with monkeypatch.context() as patch:
                patch.setattr(engine, "_put_back", _nothing)
                if first_cut == "after_the_database":
                    patch.setattr(db, "run_migrations", _fail_with(_Cut()))
                else:
                    _Scissors(patch, at=3 if first_cut == "moving" else 8)
                with pytest.raises(_Cut):
                    await engine.apply_restore(prepared, actor_label="canario", now=LATER)
            await db.close_db()
            with monkeypatch.context() as patch:
                _Scissors(patch, at=cuts)
                try:
                    await engine.undo_cut_restore()
                except _Cut:
                    cut = True
                else:
                    cut = False
            if not cut:
                break
            assert restore_moves.pending()
            await engine.undo_cut_restore()
            assert without_fetched() == before, f"undo cut at step {cuts}"
            cuts += 1

    assert cuts > 0
    assert data_tree() == before


async def test_a_place_whose_original_is_not_aside_is_never_deleted(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    await db.close_db()
    async with engine.restore_session():
        prepared = await engine.prepare_restore("latest", now=LATER)
        with monkeypatch.context() as patch:
            patch.setattr(engine, "_put_back", _nothing)
            patch.setattr(db, "run_migrations", _fail_with(_Cut()))
            with pytest.raises(_Cut):
                await engine.apply_restore(prepared, actor_label="canario", now=LATER)
    await db.close_db()
    [aside] = (settings.brain_db_path.parent / "backups").glob("before-restore-*")
    shutil.rmtree(aside / "documents" / "originals")  # somebody moved it away by hand

    with pytest.raises(BackupError):
        await engine.undo_cut_restore()

    assert household.original.read_bytes() == DOCUMENT
    assert settings.brain_db_path.is_file()
    assert restore_moves.pending()


async def test_an_unreadable_progress_file_changes_nothing(household: Household) -> None:
    await db.close_db()
    restore_moves.progress_path().write_bytes(b'{"phase": "placing"')
    before = data_tree()

    with pytest.raises(BackupError):
        await engine.undo_cut_restore()

    assert data_tree() == before
    assert engine.restore_pending()


# --- two times Ctrl+C -----------------------------------------------------------------------------


def test_a_second_ctrl_c_in_the_middle_of_the_moves_ends_in_the_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals reach only the main thread")
    home = temporary_home(tmp_path, monkeypatch)
    db._conn = None

    async def prepare_home() -> None:
        await db.open_db()
        await db.run_migrations()
        await populate(home)
        await run.run_backup(now=NOW, create_repository=True)
        await db.close_db()

    asyncio.run(prepare_home())
    before = data_tree()
    rename = restore_moves._rename
    handled: list[object] = []

    def interrupt_twice(source: Path, target: Path) -> None:
        rename(source, target)
        if not handled:
            handled.append(signal.getsignal(signal.SIGINT))
            signal.raise_signal(signal.SIGINT)  # the first asks the task to stop
            signal.raise_signal(signal.SIGINT)  # the second raises here, between two moves

    monkeypatch.setattr(restore_moves, "_rename", interrupt_twice)

    async def restore() -> None:
        async with engine.restore_session():
            prepared = await engine.prepare_restore("latest", now=LATER)
            await engine.apply_restore(prepared, actor_label="canario", now=LATER)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(restore())

    assert handled != [signal.default_int_handler]  # asyncio's own handler was in place
    assert not restore_moves.pending()
    assert data_tree() == before


async def test_a_second_ctrl_c_during_the_undo_leaves_it_for_the_next_run(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()
    remove = restore_moves._remove
    calls: list[Path] = []

    def interrupted(path: Path) -> None:
        calls.append(path)
        if len(calls) == 2:
            raise KeyboardInterrupt
        remove(path)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_migrations", _fail_with(BrainMemoryError("zz-canary")))
        patch.setattr(restore_moves, "_remove", interrupted)
        with pytest.raises(KeyboardInterrupt):
            await restore()

    assert restore_moves.pending()
    await engine.undo_cut_restore()
    assert data_tree() == before


# --- what comes back from restic is checked before anything moves ---------------------------------


def _staged(repository: Path) -> Path:
    """The folder of the snapshot's manifest inside the stand-in's repository."""
    [manifest] = repository.rglob("manifest.json")
    return manifest.parent


def _edit_manifest(staged: Path, **changes: object) -> None:
    path = staged / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8")) | changes
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _no_manifest(staged: Path) -> None:
    (staged / "manifest.json").unlink()


def _two_manifests(staged: Path) -> None:
    shutil.copyfile(staged / "manifest.json", staged / "commissioning" / "manifest.json")


def _not_json(staged: Path) -> None:
    (staged / "manifest.json").write_bytes(b"zz-canary")


def _a_missing_field(staged: Path) -> None:
    (staged / "manifest.json").write_text('{"schema_version": 27}', encoding="utf-8")


def _a_wrong_type(staged: Path) -> None:
    _edit_manifest(staged, schema_version="27")


def _a_time_without_a_zone(staged: Path) -> None:
    _edit_manifest(staged, taken_at="2026-12-24T10:00:00")


def _another_schema_than_the_database(staged: Path) -> None:
    _edit_manifest(staged, schema_version=db.latest_schema_version() - 1)


def _a_newer_schema(staged: Path) -> None:
    _edit_manifest(staged, schema_version=db.latest_schema_version() + 1)


def _another_register_than_the_manifest(staged: Path) -> None:
    _edit_manifest(staged, register_seq=41)


def _no_database(staged: Path) -> None:
    (staged / "omnibot.db").unlink()


def _a_broken_database(staged: Path) -> None:
    (staged / "omnibot.db").write_bytes(b"zz-canary-not-a-database" * 100)


def _a_stray_file(staged: Path) -> None:
    (staged.parent / "zz-stray.txt").write_bytes(b"zz-canary")


@pytest.mark.parametrize(
    "tamper, reason",
    [
        (_no_manifest, BackupFailure.FAILED),
        (_two_manifests, BackupFailure.FAILED),
        (_not_json, BackupFailure.FAILED),
        (_a_missing_field, BackupFailure.FAILED),
        (_a_wrong_type, BackupFailure.FAILED),
        (_a_time_without_a_zone, BackupFailure.FAILED),
        (_another_schema_than_the_database, BackupFailure.FAILED),
        (_a_newer_schema, BackupFailure.SCHEMA_TOO_NEW),
        (_another_register_than_the_manifest, BackupFailure.FAILED),
        (_no_database, BackupFailure.FAILED),
        (_a_broken_database, BackupFailure.UNHEALTHY),
        (_a_stray_file, BackupFailure.FAILED),
    ],
)
async def test_a_snapshot_that_is_not_one_of_ours_moves_nothing(
    household: Household, tamper: Callable[[Path], None], reason: BackupFailure
) -> None:
    await back_up()
    await db.close_db()
    tamper(_staged(household.home.repository))
    before = data_tree()

    with pytest.raises(BackupError) as refused:
        await restore()

    assert refused.value.reason is reason
    assert data_tree() == before
    assert not restoring().exists()


def _link_to_folder(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), a symbolic link elsewhere."""
    if sys.platform == "win32":
        import _winapi  # noqa: PLC0415 - Windows only

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


async def test_a_link_in_the_fetched_tree_leads_no_copy_outside(
    household: Household, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await back_up()
    await db.close_db()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "zz-private.txt").write_bytes(b"zz-canary-private")
    fetch = engine.restic.fetch

    async def fetch_and_link(config: restic.ResticConfig, snapshot: str, target: Path) -> None:
        await fetch(config, snapshot, target)
        [manifest] = restoring().rglob("manifest.json")
        _link_to_folder(manifest.parent / "commissioning" / "fuera", outside)

    monkeypatch.setattr(engine.restic, "fetch", fetch_and_link)
    before = data_tree()

    with pytest.raises(BackupError):
        await restore()

    assert data_tree() == before
    assert (outside / "zz-private.txt").read_bytes() == b"zz-canary-private"


async def test_a_leftover_of_an_earlier_restore_is_emptied(household: Household) -> None:
    await back_up()
    await db.close_db()
    leftover = restoring() / "zz" / "omnibot.db"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"zz-canary-in-the-clear")

    await restore()

    assert not restoring().exists()


@pytest.mark.parametrize("fails", [False, True])
async def test_a_read_only_mark_in_the_fetched_copy_stops_nothing(
    household: Household, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    # restic puts back Windows attributes, and Windows refuses to remove a read-only folder.
    await back_up()
    await db.close_db()
    fetch = engine.restic.fetch

    async def fetch_read_only(config: restic.ResticConfig, snapshot: str, target: Path) -> None:
        await fetch(config, snapshot, target)
        for path in sorted(restoring().rglob("*"), reverse=True):
            path.chmod(stat.S_IREAD if path.is_file() else stat.S_IREAD | stat.S_IEXEC)

    monkeypatch.setattr(engine.restic, "fetch", fetch_read_only)
    before = data_tree()

    if fails:
        monkeypatch.setattr(db, "run_migrations", _fail_with(BrainMemoryError("zz-canary")))
        with pytest.raises(BackupError):
            await restore()
        assert data_tree() == before
    else:
        await restore()
        documents = settings.documents_dir
        assert all(path.stat().st_mode & stat.S_IWUSR for path in documents.rglob("*"))

    assert not restoring().exists()


async def test_a_wrong_password_moves_nothing(household: Household) -> None:
    await back_up()
    await db.close_db()
    household.home.fake.script(exits={"restore": 12}, says="zz-canary-restic-output")
    before = data_tree()

    with pytest.raises(BackupError) as refused:
        await restore()

    assert refused.value.reason is BackupFailure.WRONG_PASSWORD
    assert data_tree() == before


async def test_a_restore_waits_for_no_backup_and_no_other_restore(household: Household) -> None:
    await back_up()
    await db.close_db()
    before = data_tree()

    async with backup_lock():
        with pytest.raises(BackupError) as refused:
            await restore()

    assert refused.value.reason is BackupFailure.BUSY
    assert data_tree() == before
    assert "restore" not in household.home.fake.commands()


async def test_the_lock_is_held_from_the_fetch_to_the_undo(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await back_up()
    await db.close_db()
    held: list[str] = []

    async def is_held(where: str) -> None:
        with pytest.raises(BackupError) as refused:
            async with backup_lock():
                pass
        assert refused.value.reason is BackupFailure.BUSY
        held.append(where)

    fetch, undo = engine.restic.fetch, restore_moves.undo

    async def fetch_and_look(config: restic.ResticConfig, snapshot: str, target: Path) -> None:
        await is_held("fetch")
        await fetch(config, snapshot, target)

    def undo_and_look() -> None:
        lock = sqlite3.connect(lock_file(), timeout=0, isolation_level=None)
        with closing(lock), pytest.raises(sqlite3.OperationalError):
            lock.execute("BEGIN EXCLUSIVE")
        held.append("undo")
        undo()

    monkeypatch.setattr(engine.restic, "fetch", fetch_and_look)
    monkeypatch.setattr(restore_moves, "undo", undo_and_look)
    monkeypatch.setattr(db, "run_migrations", _fail_with(BrainMemoryError("zz-canary")))

    with pytest.raises(BackupError):
        await restore()

    assert held == ["fetch", "undo"]


def test_every_reason_has_advice_without_a_path() -> None:
    for reason in BackupFailure:
        said = engine.advice(reason)
        assert said.endswith(".")
        assert "\\" not in said
    assert (
        engine.advice(BackupFailure.SCHEMA_TOO_NEW) == "Actualiza el servidor antes de restaurar."
    )
    assert engine.RESTORE_PENDING == "Hay una restauración a medias: ejecuta `just restore`."


# --- with restic itself ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not in PATH")
async def test_with_the_real_restic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = temporary_home(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "restic_executable", "restic")
    assert settings.backup_password_file is not None
    settings.backup_password_file.write_text(secrets.token_hex(16), encoding="utf-8")
    config = restic.config_from_settings()
    db._conn = None
    await db.open_db()
    try:
        await db.run_migrations()
        household = await populate(home)
        # `cat config --json` says "no repository" (exit 10), `init --json` makes one.
        assert await restic.ensure_repository(config)
        assert not await restic.ensure_repository(config)
        started = time.monotonic()
        snapshot = await run.run_backup(now=NOW)
        backed_up = time.monotonic() - started
        await restic.verify(config)  # `check --json` exits 0 on a sound repository
        [listed] = await restic.list_snapshots(config)
        assert listed.id == snapshot
        await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, household.fact))

        started = time.monotonic()
        await restore(snapshot[:8])
        restored = time.monotonic() - started

        assert not restoring().exists()
        assert household.original.read_bytes() == DOCUMENT
        assert f"{CANARY}-dato".encode() not in database_bytes()
        assert KEPT.encode() in database_bytes()
        size = sum(path.stat().st_size for path in home.repository.rglob("*") if path.is_file())
        with caplog.at_level("INFO"):
            logging.getLogger(__name__).info(
                "real restic: backup %.1f s, restore %.1f s, repository %d bytes",
                backed_up,
                restored,
                size,
            )
        sys.stdout.write(caplog.messages[-1] + "\n")

        # A drive that loses data in silence: one byte of the largest file, the size unchanged.
        pack = max((home.repository / "data").rglob("*"), key=lambda path: path.stat().st_size)
        damaged = bytearray(pack.read_bytes())
        damaged[len(damaged) // 2] ^= 0xFF
        pack.chmod(0o600)
        pack.write_bytes(damaged)
        with pytest.raises(BackupError) as caught:
            await restic.verify(config)
        assert caught.value.reason is BackupFailure.CHECK_FAILED
    finally:
        await db.close_db()
