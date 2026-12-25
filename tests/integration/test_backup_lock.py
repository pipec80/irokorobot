"""One backup or restore at a time, across processes and against a second Ctrl+C (Plan 0097).

Real files, a real second process and the real command; only restic is a stand-in.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
import shutil
import stat
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

import aiosqlite
import pytest
from server.backup import lock, restic, run, snapshot, workers
from server.backup.lock import backup_lock, lock_file
from server.backup.snapshot import staging_folder
from server.exceptions import BackupError, BackupFailure
from server.settings import settings

from scripts.harness_process import child_environment
from server import db
from tests.support.backup_home import (
    BackupHome,
    make_database,
    recorded_success,
    set_up_backup_home,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence
    from pathlib import Path

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)

# Holds the lock until its standard input closes, or until it is killed.
_HOLDER = """
import asyncio, sys
from server.backup.lock import backup_lock

async def main():
    async with backup_lock():
        print("held", flush=True)
        await asyncio.to_thread(sys.stdin.readline)

asyncio.run(main())
"""

# The real `iroko-admin backup`, with a real SIGINT raised in its main thread twice while restic
# is saving: what Ctrl+C twice does. Windows cannot send Ctrl+C to one process, so it raises it.
_TWICE_INTERRUPTED = """
import _thread, signal, sys, threading, time
from pathlib import Path
from server import admin_cli

calls = Path(sys.argv[1])

def press_twice():
    while not (calls.is_file() and '"backup"' in calls.read_text(encoding="utf-8")):
        time.sleep(0.05)
    _thread.interrupt_main(signal.SIGINT)
    time.sleep(0.7)
    _thread.interrupt_main(signal.SIGINT)

threading.Thread(target=press_twice, daemon=True).start()
sys.argv = ["iroko-admin", "backup"]
admin_cli.main()
"""


@pytest.fixture
async def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackupHome:
    """A home with a database, closed, and a repository on the drive."""
    home = set_up_backup_home(tmp_path, monkeypatch)
    monkeypatch.setattr(run, "_one_run", asyncio.Lock())  # bound to this test's loop
    await make_database(monkeypatch)
    home.plug_in_repository()
    return home


@pytest.fixture
async def opened(home: BackupHome) -> AsyncIterator[BackupHome]:
    await db.open_db()
    yield home
    await db.close_db()


def _leave_a_copy() -> Path:
    staging_folder().mkdir(parents=True, exist_ok=True)
    copy = staging_folder() / "omnibot.db"
    copy.write_bytes(b"canary copy")
    return copy


def _is_taken() -> bool:
    """Whether another holder is refused right now."""
    try:
        lock._acquire(lock_file()).close()
    except BackupError as exc:
        return exc.reason is BackupFailure.BUSY
    return False


# --- the lock --------------------------------------------------------------------------------------


async def test_the_lock_refuses_a_second_holder_and_is_free_after(home: BackupHome) -> None:
    async with backup_lock():
        with pytest.raises(BackupError) as refused:
            async with backup_lock():
                pytest.fail("two holders")

    assert refused.value.reason is BackupFailure.BUSY
    assert lock_file() == home.data / "backups" / "backup.lock"
    assert not _is_taken()


async def test_a_lock_that_cannot_be_made_fails_with_a_closed_reason(
    home: BackupHome, tmp_path: Path
) -> None:
    lock_file().parent.write_text("a file where the folder goes", encoding="utf-8")

    with pytest.raises(BackupError) as failed:
        async with backup_lock():
            pytest.fail("locked")

    assert failed.value.reason is BackupFailure.FAILED
    assert str(tmp_path) not in str(failed.value)
    assert failed.value.__cause__ is None
    assert failed.value.__suppress_context__


async def test_a_read_only_lock_file_refuses_instead_of_excluding_nobody(
    home: BackupHome,
) -> None:
    lock_file().parent.mkdir(parents=True, exist_ok=True)
    lock_file().touch()
    lock_file().chmod(stat.S_IREAD)
    try:
        with pytest.raises(BackupError) as failed:
            async with backup_lock():
                pytest.fail("locked a file nobody can lock")
    finally:
        lock_file().chmod(stat.S_IREAD | stat.S_IWRITE)

    assert failed.value.reason is BackupFailure.FAILED
    assert "carpeta de datos" in run.advice(failed.value.reason)
    async with backup_lock():
        assert _is_taken()


def test_looking_for_a_holder_makes_no_file(home: BackupHome) -> None:
    lock_file().unlink(missing_ok=True)

    assert not lock.held_elsewhere()
    assert not lock_file().exists()


async def test_looking_for_a_holder_sees_it(home: BackupHome) -> None:
    async with backup_lock():
        assert lock.held_elsewhere()
    assert not lock.held_elsewhere()


async def test_a_run_holds_the_lock_from_before_staging_until_after_the_removal(
    opened: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    taken: list[tuple[str, bool]] = []
    real_stage, real_save, real_remove = run.stage_snapshot, restic.save, run.remove_or_report

    async def stage(staging: Path, *, now: datetime) -> snapshot.StagedSnapshot:
        taken.append(("stage", _is_taken()))
        return await real_stage(staging, now=now)

    async def save(config: restic.ResticConfig, paths: Sequence[Path]) -> str:
        taken.append(("save", _is_taken()))
        return await real_save(config, paths)

    async def remove(folder: Path) -> bool:
        taken.append(("remove", _is_taken()))
        return await real_remove(folder)

    monkeypatch.setattr(run, "stage_snapshot", stage)
    monkeypatch.setattr(restic, "save", save)
    monkeypatch.setattr(run, "remove_or_report", remove)

    await run.run_backup(now=NOW)

    assert taken == [("stage", True), ("save", True), ("remove", True)]
    assert not _is_taken()


@pytest.mark.process
async def test_another_process_holding_the_lock_refuses_the_run_and_keeps_its_copy(
    home: BackupHome, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    environment = child_environment() | {"BRAIN_DB_PATH": str(home.database)}
    holder = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HOLDER,
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None
        async with asyncio.timeout(60):
            assert (await holder.stdout.readline()).strip() == b"held"
        copy = _leave_a_copy()  # what the holder has staged
        await db.open_db()
        try:
            with pytest.raises(BackupError) as refused:
                await run.run_backup(now=NOW, create_repository=True)
            await run.remove_leftover_staging()
        finally:
            await db.close_db()

        assert refused.value.reason is BackupFailure.BUSY
        assert "Hay otro respaldo o una restauración en curso" in run.advice(refused.value.reason)
        assert copy.read_bytes() == b"canary copy"
        assert home.fake.calls() == []
        assert recorded_success(home.database) is None
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    finally:
        holder.kill()  # a process that dies gives the lock back
        await holder.wait()

    await run.remove_leftover_staging()
    assert not staging_folder().exists()


# --- what was staged is still there ----------------------------------------------------------------


async def test_a_staged_file_that_vanished_during_the_save_is_an_incomplete_backup(
    opened: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = restic.save

    async def save(config: restic.ResticConfig, paths: Sequence[Path]) -> str:
        saved = await real(config, paths)
        (staging_folder() / "manifest.json").unlink()
        return saved

    monkeypatch.setattr(restic, "save", save)

    with pytest.raises(BackupError) as failed:
        await run.run_backup(now=NOW)

    assert failed.value.reason is BackupFailure.INCOMPLETE
    assert await run.last_backup_at() is None


# --- a second Ctrl+C cancels every task ------------------------------------------------------------


type _Hold = tuple[threading.Event, threading.Event]


def _held_call(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    name: str,
    when: Callable[..., bool] = lambda *_args: True,
) -> _Hold:
    """Block the worker thread that calls ``target.name`` until released, then let it work."""
    started, release = threading.Event(), threading.Event()
    real = getattr(target, name)

    def held(*args: object, **kwargs: object) -> object:
        if when(*args):
            started.set()
            assert release.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, held)
    return started, release


def _held_online_copy(monkeypatch: pytest.MonkeyPatch) -> _Hold:
    """Block the database's own thread in the middle of the online copy."""
    started, release = threading.Event(), threading.Event()
    real = aiosqlite.Connection.backup

    def hold(*_progress: int) -> None:
        started.set()
        assert release.wait(30)

    async def held(self: aiosqlite.Connection, target: object) -> None:
        await real(self, target, progress=hold)  # type: ignore[arg-type]  # a sqlite3 connection

    monkeypatch.setattr(aiosqlite.Connection, "backup", held)
    return started, release


def _hold_at(step: str, monkeypatch: pytest.MonkeyPatch) -> _Hold:
    match step:
        case "database":
            return _held_online_copy(monkeypatch)
        case "strip":
            return _held_call(monkeypatch, snapshot, "_strip_biometrics")
        case "restic":
            return _held_call(
                monkeypatch, restic, "_run", lambda _config, args, _failures: args[0] == "backup"
            )
        case _:  # the removal of the staged copy, after restic
            return _held_call(
                monkeypatch, shutil, "rmtree", lambda folder: (folder / "omnibot.db").exists()
            )


def _sweep() -> None:
    """Cancel every task but this one, as ``asyncio.run`` does after a second Ctrl+C."""
    for task in asyncio.all_tasks() - {asyncio.current_task()}:
        task.cancel()


@pytest.mark.parametrize("step", ["database", "strip", "restic", "removal"])
async def test_a_sweep_of_every_task_waits_for_the_worker_thread(
    opened: BackupHome, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    started, release = _hold_at(step, monkeypatch)
    backup = asyncio.create_task(run.run_backup(now=NOW))
    assert await asyncio.to_thread(started.wait, 30)
    try:
        for _ in range(2):
            _sweep()
            await asyncio.sleep(0.2)
            assert not backup.done()
        assert (staging_folder() / "omnibot.db").is_file()
        assert _is_taken()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await backup

    assert not staging_folder().exists()
    assert not _is_taken()


async def test_a_sweep_does_not_cut_the_retries_of_a_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "staging"
    folder.mkdir()
    tried = threading.Event()

    def refuse(*_args: object) -> None:
        tried.set()
        raise PermissionError("zz-canary-held")

    monkeypatch.setattr(shutil, "rmtree", refuse)
    monkeypatch.setattr(workers, "_REMOVAL_PAUSE_S", 0.3)
    removal = asyncio.create_task(workers.remove_or_report(folder))
    assert await asyncio.to_thread(tried.wait, 30)

    _sweep()

    with pytest.raises(asyncio.CancelledError):
        await removal
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.__dict__["event"] == "backup.staging_left"


@pytest.mark.process
async def test_two_ctrl_c_on_the_command_leave_restic_its_files(
    home: BackupHome, tmp_path: Path
) -> None:
    home.fake.script(sleep_s=3.0, sleep_on="backup")
    environment = child_environment() | {
        "BRAIN_DB_PATH": str(home.database),
        "DOCUMENTS_DIR": str(settings.documents_dir),
        "BACKUP_REPOSITORY": str(home.repository),
        "BACKUP_PASSWORD_FILE": str(settings.backup_password_file),
        "RESTIC_EXECUTABLE": home.fake.executable,
        "SERVER_PORT": "9",  # nobody listens: the command must not find a server
    }
    calls = tmp_path / "fake-restic" / "calls.jsonl"
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", _TWICE_INTERRUPTED, str(calls)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )

    assert done.returncode != 0, done.stderr
    assert "Respaldando" in done.stdout
    assert "Respaldo interrumpido" in done.stdout
    [saved] = home.saved_databases()  # restic read every file it was given
    assert (saved.parent / "manifest.json").is_file()
    assert not staging_folder().exists()
    assert not _is_taken()
