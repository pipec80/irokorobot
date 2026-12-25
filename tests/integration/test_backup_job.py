"""The automatic backups: once a day, when nobody is talking, and before a migration (Plan 0097).

Real database, real files and real child processes; only restic is a stand-in.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
import shutil
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from server.backup import job, run
from server.backup.snapshot import staging_folder
from server.exceptions import BackupError, BackupFailure
from server.idle_gate import IdleGate
from server.main import app, lifespan
from server.memory.meta import set_flag
from server.settings import Settings, settings
from server.timestamps import instant_text

from server import db, main
from tests.support.backup_home import (
    BackupHome,
    make_database,
    recorded_success,
    schema_version,
    set_up_backup_home,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
_ONE_DAY = timedelta(hours=24)


@dataclass
class _Clock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@dataclass(frozen=True)
class Automatic:
    """A home with automatic backups on, a clock and a gate that a test drives."""

    home: BackupHome
    clock: _Clock
    gate: IdleGate


@pytest.fixture
def automatic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Automatic:
    home = set_up_backup_home(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "backup_enabled", True)
    clock, gate = _Clock(), IdleGate(timedelta(seconds=120))
    monkeypatch.setattr(job, "utc_now", clock)
    monkeypatch.setattr(job, "idle_gate", gate)
    monkeypatch.setattr(run, "_one_run", asyncio.Lock())  # bound to this test's loop
    return Automatic(home, clock, gate)


@pytest.fixture
async def opened(automatic: Automatic, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Automatic]:
    """The automatic home with its database open and its repository there."""
    await make_database(monkeypatch)
    automatic.home.plug_in_repository()
    await db.open_db()
    yield automatic
    await job.stop_background_job()
    await db.close_db()


async def _record_last(moment: datetime) -> None:
    await set_flag("backup_last_ok_at", instant_text(moment))


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def _events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if getattr(record, "event", None) == event]


async def _until(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(30):
        while not true():
            await asyncio.sleep(0.02)


# --- when it is due ------------------------------------------------------------------------------


async def test_it_runs_when_a_day_passed_and_nobody_is_talking(opened: Automatic) -> None:
    await _record_last(NOW - _ONE_DAY)

    delay = await job._run_once()

    assert opened.home.fake.commands() == ["version", "backup"]
    assert await run.last_backup_at() == NOW
    assert delay == 3600


async def test_it_waits_while_a_turn_is_in_flight(opened: Automatic) -> None:
    opened.gate.request_started()

    delay = await job._run_once()

    assert opened.home.fake.calls() == []
    assert delay < 3600  # a household that talks at every hour must still be backed up
    opened.gate.request_finished()
    await job._run_once()
    assert "backup" in opened.home.fake.commands()


async def test_it_does_not_run_twice_in_a_day(opened: Automatic) -> None:
    await job._run_once()

    opened.clock.now = NOW + _ONE_DAY - timedelta(minutes=1)
    assert await job._run_once() == 3600
    assert opened.home.fake.commands().count("backup") == 1

    opened.clock.now = NOW + _ONE_DAY
    await job._run_once()
    assert opened.home.fake.commands().count("backup") == 2


@pytest.mark.parametrize(
    "stored",
    ["2027-03-01T00:00:00.000000+00:00", "zz-unreadable", "2026-12-24T09:00:00"],
    ids=["in-the-future", "unreadable", "naive"],
)
async def test_a_last_success_that_cannot_be_trusted_is_due(opened: Automatic, stored: str) -> None:
    await set_flag("backup_last_ok_at", stored)

    await job._run_once()

    assert await run.last_backup_at() == NOW


# --- failures ------------------------------------------------------------------------------------


async def test_a_failure_keeps_the_server_up_and_is_retried_next_hour(
    opened: Automatic, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    await _record_last(NOW - 2 * _ONE_DAY)
    opened.home.fake.script(exits={"backup": 12}, says="zz-canary-restic-output")

    delay = await job._run_once()  # nothing is raised

    assert delay == 3600
    [record] = _errors(caplog)
    assert record.__dict__["event"] == "backup.failed"
    assert record.__dict__["reason"] == "wrong_password"
    assert str(tmp_path) not in record.getMessage()
    assert "zz-canary" not in caplog.text
    assert await run.last_backup_at() == NOW - 2 * _ONE_DAY


async def test_an_unexpected_error_is_logged_by_its_class_only(
    opened: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(job, "run_backup", AsyncMock(side_effect=RuntimeError("zz-canary-path")))

    delay = await job._run_once()

    assert delay == 3600
    [record] = _errors(caplog)
    assert record.__dict__["event"] == "backup.failed"
    assert "RuntimeError" in record.getMessage()
    assert "zz-canary" not in caplog.text


async def test_the_loop_survives_a_failure_and_tries_again(
    opened: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(job, "_INTERVAL_S", 0.05)
    opened.home.fake.script(exits={"backup": 1})

    job.start_background_job()
    await _until(lambda: bool(_events(caplog, "backup.failed")))
    opened.home.fake.script(exits={})
    await _until(lambda: bool(_events(caplog, "backup.saved")))
    await job.stop_background_job()

    assert await run.last_backup_at() == NOW


# --- only a person creates the repository (D-11) -------------------------------------------------


async def test_the_automatic_backups_never_create_a_repository(
    automatic: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await make_database(monkeypatch, version=26)
    await db.open_db()
    try:
        await job._run_once()
        with pytest.raises(RuntimeError, match="repository_missing"):
            await job.backup_before_migration(now=NOW)

        [record] = _events(caplog, "backup.failed")
        assert record.__dict__["reason"] == "repository_missing"
        assert "init" not in automatic.home.fake.commands()
        assert not automatic.home.repository.exists()

        automatic.home.plug_in_repository()
        automatic.clock.now = NOW + timedelta(hours=1)
        await job._run_once()
        assert await run.last_backup_at() == NOW + timedelta(hours=1)
        assert "init" not in automatic.home.fake.commands()
    finally:
        await db.close_db()


# --- the staging folder --------------------------------------------------------------------------


@pytest.mark.parametrize("exits", [{}, {"backup": 3}], ids=["success", "failure"])
async def test_the_staging_folder_never_survives(opened: Automatic, exits: dict[str, int]) -> None:
    opened.home.fake.script(exits=exits)

    await job._run_once()

    assert "backup" in opened.home.fake.commands()
    assert not staging_folder().exists()


async def test_a_stop_waits_for_restic_before_the_staging_folder_goes(opened: Automatic) -> None:
    opened.home.fake.script(sleep_s=1.0)
    backup = asyncio.create_task(run.run_backup(now=NOW))
    await _until(lambda: "backup" in opened.home.fake.commands())

    backup.cancel()
    await asyncio.sleep(0.2)
    backup.cancel()  # a second stop does not pull the files from under restic either
    await asyncio.sleep(0.1)

    assert not backup.done()
    assert (staging_folder() / "omnibot.db").is_file()
    with pytest.raises(asyncio.CancelledError):
        await backup
    assert not staging_folder().exists()
    assert len(opened.home.saved_databases()) == 1
    assert await run.last_backup_at() == NOW


async def test_only_one_backup_runs_at_a_time(opened: Automatic) -> None:
    opened.home.fake.script(sleep_s=0.3)

    await asyncio.gather(run.run_backup(now=NOW), run.run_backup(now=NOW))

    assert opened.home.fake.commands() == ["version", "backup", "version", "backup"]


async def test_a_staging_folder_that_cannot_be_removed_is_reported(
    opened: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("zz-canary-held")

    opened.home.fake.script(exits={"backup": 1})
    monkeypatch.setattr(shutil, "rmtree", refuse)

    with pytest.raises(BackupError) as failed:  # the folder is not there yet, so it stages
        await run.run_backup(now=NOW)

    assert failed.value.reason is BackupFailure.FAILED
    [record] = _events(caplog, "backup.staging_left")
    assert record.levelno == logging.ERROR
    assert "PermissionError" in record.getMessage()
    assert "zz-canary" not in caplog.text


# --- inside the server ---------------------------------------------------------------------------


@pytest.fixture
def server(automatic: Automatic, monkeypatch: pytest.MonkeyPatch) -> Automatic:
    """The automatic home ready for a real lifespan: the database and no model."""
    for switch in (
        "face_authentication_enabled",
        "speaker_authentication_enabled",
        "document_queue_enabled",
    ):
        monkeypatch.setattr(settings, switch, False)
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    monkeypatch.setattr(main, "remove_leftover_staging", run.remove_leftover_staging)
    monkeypatch.setattr(main, "utc_now", automatic.clock)
    return automatic


async def test_a_pending_migration_is_preceded_by_a_backup(
    server: Automatic, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.gate.request_started()  # the daily job waits; only the migration's backup runs
    await make_database(monkeypatch, version=26)
    server.home.plug_in_repository()

    async with lifespan(app):
        assert app.state.ready is True

    [saved] = server.home.saved_databases()
    assert schema_version(saved) == 26
    manifest = json.loads((saved.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 26
    assert schema_version(server.home.database) == db.latest_schema_version()
    assert recorded_success(server.home.database) == instant_text(NOW)


async def test_a_failed_backup_before_a_migration_stops_the_start(
    server: Automatic, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await make_database(monkeypatch, version=26)  # and the drive holds no repository

    with pytest.raises(RuntimeError) as stopped:
        async with lifespan(app):
            pytest.fail("the server started")

    message = str(stopped.value)
    assert "repository_missing" in message
    assert "«just backup»" in message  # repair it...
    assert "BACKUP_ENABLED=false" in message  # ...or update without it
    assert str(tmp_path) not in message
    assert schema_version(server.home.database) == 26
    assert "init" not in server.home.fake.commands()
    assert not staging_folder().exists()


async def test_a_new_database_starts_with_no_backup(
    server: Automatic, caplog: pytest.LogCaptureFixture
) -> None:
    server.gate.request_started()

    async with lifespan(app):
        assert app.state.ready is True

    assert server.home.fake.calls() == []
    assert _errors(caplog) == []


async def test_with_the_switch_off_nothing_looks_for_restic(
    server: Automatic, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backup_enabled", False)
    await make_database(monkeypatch, version=26)
    server.home.plug_in_repository()

    async with lifespan(app):
        assert job._task is None

    assert server.home.fake.calls() == []
    assert schema_version(server.home.database) == db.latest_schema_version()


async def test_a_stop_of_the_server_waits_for_the_backup_before_closing_the_database(
    server: Automatic, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_database(monkeypatch)
    server.home.plug_in_repository()
    server.home.fake.script(sleep_s=1.0)

    async with lifespan(app):
        await _until(lambda: "backup" in server.home.fake.commands())

    assert len(server.home.saved_databases()) == 1
    assert recorded_success(server.home.database) == instant_text(NOW)
    assert not staging_folder().exists()
    assert not db.is_open()


@pytest.mark.parametrize("age, warned", [(timedelta(days=4), 1), (timedelta(days=3), 0)])
async def test_the_start_warns_when_the_last_backup_is_older_than_three_days(
    opened: Automatic,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    age: timedelta,
    warned: int,
) -> None:
    looked = asyncio.Event()

    async def first_look() -> float:
        looked.set()
        return 3600.0

    await _record_last(NOW - age)
    monkeypatch.setattr(job, "_run_once", first_look)

    job.start_background_job()
    async with asyncio.timeout(30):
        await looked.wait()  # the warning comes before the first look
    await job.stop_background_job()

    records = _events(caplog, "backup.stale")
    assert len(records) == warned
    assert all(record.levelno == logging.WARNING for record in records)


async def test_the_start_removes_the_staging_folder_a_killed_backup_left(
    server: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "backup_enabled", False)
    monkeypatch.setattr(settings, "memory_enabled", False)
    staging_folder().mkdir(parents=True)
    (staging_folder() / "omnibot.db").write_bytes(b"canary copy")
    neighbour = staging_folder().parent.parent / "keep.txt"
    neighbour.write_text("keep", encoding="utf-8")

    async with lifespan(app):
        assert not staging_folder().exists()

    assert neighbour.read_text(encoding="utf-8") == "keep"
    assert len(_events(caplog, "backup.staging_leftover")) == 1
    assert server.home.fake.calls() == []


async def test_a_leftover_that_cannot_be_removed_does_not_stop_the_start(
    server: Automatic,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(str(tmp_path))

    monkeypatch.setattr(settings, "memory_enabled", False)
    staging_folder().mkdir(parents=True)
    monkeypatch.setattr(shutil, "rmtree", refuse)

    async with lifespan(app):
        assert app.state.ready is True

    [record] = _errors(caplog)
    assert record.__dict__["event"] == "backup.staging_left"
    assert "PermissionError" in record.getMessage()
    assert str(tmp_path) not in record.getMessage()


async def test_automatic_backups_without_the_memory_are_warned_about(
    server: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "memory_enabled", False)

    async with lifespan(app):
        assert app.state.ready is True

    [record] = _events(caplog, "backup.memory_off")
    assert record.levelno == logging.WARNING
    assert "MEMORY_ENABLED" in record.getMessage()
    assert server.home.fake.calls() == []


@pytest.mark.parametrize("memory, backups", [(True, True), (False, False)])
async def test_no_warning_when_the_backups_run_or_are_off(
    server: Automatic,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    memory: bool,
    backups: bool,
) -> None:
    server.gate.request_started()
    monkeypatch.setattr(settings, "memory_enabled", memory)
    monkeypatch.setattr(settings, "backup_enabled", backups)

    async with lifespan(app):
        assert app.state.ready is True

    assert _events(caplog, "backup.memory_off") == []


async def test_the_leftover_goes_before_the_database_opens_with_the_backups_on(
    server: Automatic, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.gate.request_started()
    staging_folder().mkdir(parents=True)
    (staging_folder() / "omnibot.db").write_bytes(b"canary copy")
    left_at_open: list[bool] = []
    real_open = main.open_db

    async def opening() -> None:
        left_at_open.append(staging_folder().exists())
        await real_open()

    monkeypatch.setattr(main, "open_db", opening)

    async with lifespan(app):
        assert app.state.ready is True

    assert left_at_open == [False]


async def test_the_backup_job_stops_after_the_other_jobs_and_before_the_database(
    server: Automatic, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.gate.request_started()
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    stopped: list[str] = []

    def recording(name: str, real: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        async def stop() -> None:
            stopped.append(name)
            await real()

        return stop

    for name, module in (
        ("backup", main.backup_job),
        ("retention", main.retention),
        ("conversation", main.conversation_jobs),
    ):
        monkeypatch.setattr(
            module, "stop_background_job", recording(name, module.stop_background_job)
        )
    monkeypatch.setattr(main, "close_db", recording("database", main.close_db))

    async with lifespan(app):
        assert app.state.ready is True

    assert stopped == ["conversation", "retention", "backup", "database"]


# --- databases the pre-migration backup must read right ------------------------------------------


async def test_the_first_schema_is_saved_although_it_cannot_record_the_success(
    automatic: Automatic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await make_database(monkeypatch, version=1)
    automatic.home.plug_in_repository()
    await db.open_db()
    try:
        cursor = await db.get_conn().execute("SELECT 1 FROM sqlite_master WHERE name = 'meta'")
        assert await cursor.fetchone() is None
        await cursor.close()

        await job.backup_before_migration(now=NOW)
    finally:
        await db.close_db()

    assert len(automatic.home.saved_databases()) == 1
    assert _events(caplog, "backup.unrecorded") == []


async def test_a_newer_schema_is_not_backed_up_as_a_pending_migration(opened: Automatic) -> None:
    await db.get_conn().execute(f"PRAGMA user_version = {db.latest_schema_version() + 1}")

    await job.backup_before_migration(now=NOW)

    assert opened.home.fake.calls() == []


def test_a_test_that_builds_its_own_settings_reads_no_backup_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "BACKUP_ENABLED=true\n"
        f"BACKUP_REPOSITORY={tmp_path / 'real-drive'}\n"
        f"BACKUP_PASSWORD_FILE={tmp_path / 'real-password.txt'}\n"
        "RESTIC_EXECUTABLE=canary-restic\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    built = Settings()

    assert built.backup_enabled is False
    assert built.backup_repository is None
    assert built.backup_password_file is None
    assert built.restic_executable == "restic"
