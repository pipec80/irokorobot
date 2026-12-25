"""`iroko-admin backup` and the backup line of `iroko-admin health` (Plan 0097 D-4, D-5, D-11)."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import socket
import sqlite3
import sys
import threading
from typing import TYPE_CHECKING

import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.backup import restic, run
from server.backup.lock import backup_lock
from server.backup.snapshot import staging_folder
from server.exceptions import BackupError, BackupFailure
from server.memory.meta import set_flag
from server.settings import settings
from server.timestamps import instant_text

from server import admin_cli, db
from tests.support.backup_home import (
    BackupHome,
    make_database,
    recorded_success,
    schema_version,
    set_up_backup_home,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
_STARTING = "Respaldando: puede tardar unos minutos, no desconectes el disco."
_UNTRUSTED_DATE = (
    "Último respaldo: fecha no confiable (está en el futuro): revisa el reloj del equipo."
)


@pytest.fixture
async def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackupHome:
    """A home with a database and no repository yet; the automatic switch stays off."""
    home = set_up_backup_home(tmp_path, monkeypatch)
    monkeypatch.setattr(run, "_one_run", asyncio.Lock())  # bound to this test's loop
    await make_database(monkeypatch)
    return home


def _nobody(prompt: str) -> str:
    pytest.fail(f"the command asked: {prompt}")


async def _admin(command: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = await run_admin_command(
        AdminRequest(command=command),
        read_text=_nobody,
        read_secret=_nobody,
        write_text=lines.append,
        now=instant_text(NOW),
    )
    return code, lines


def _after_the_database_line(lines: list[str]) -> str:
    """What the command said, without the line that names the database (every command has it)."""
    return "\n".join(line for line in lines if not line.startswith("Base de datos:"))


# --- the backup by hand --------------------------------------------------------------------------


async def test_admin_backup_creates_the_repository_when_it_is_missing(
    home: BackupHome, tmp_path: Path
) -> None:
    code, lines = await _admin("backup")

    assert code == 0
    assert "init" in home.fake.commands()
    said = _after_the_database_line(lines)
    assert "Se creó un repositorio nuevo" in said
    assert "Respaldo guardado" in said
    assert str(tmp_path) not in said
    assert recorded_success(home.database) == instant_text(NOW)
    assert not staging_folder().exists()

    code, lines = await _admin("backup")
    assert code == 0
    assert "Se creó" not in _after_the_database_line(lines)
    assert home.fake.commands().count("init") == 1


def test_admin_backup_needs_the_server_stopped_and_no_pin(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["iroko-admin", "backup"])
    monkeypatch.setattr("builtins.input", _nobody)
    monkeypatch.setattr(admin_cli.getpass, "getpass", _nobody)

    monkeypatch.setattr(admin_cli, "_server_answers", lambda: True)
    with pytest.raises(SystemExit) as refused:
        admin_cli.main()
    assert refused.value.code == 1
    assert home.fake.calls() == []

    monkeypatch.setattr(admin_cli, "_server_answers", lambda: False)
    with pytest.raises(SystemExit) as saved:
        admin_cli.main()
    assert saved.value.code == 0
    assert "backup" in home.fake.commands()


async def test_admin_backup_saves_an_older_database_without_migrating_it(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.database.unlink()
    await make_database(monkeypatch, version=26)

    code, _lines = await _admin("backup")

    assert code == 0
    [saved] = home.saved_databases()
    assert schema_version(saved) == 26
    assert schema_version(home.database) == 26


async def test_admin_backup_without_the_paths_says_not_configured(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "backup_repository", None)

    code, lines = await _admin("backup")

    assert code == 1
    said = _after_the_database_line(lines)
    assert "not_configured" in said
    assert "BACKUP_REPOSITORY" in said
    assert home.fake.calls() == []


@pytest.mark.parametrize(
    "exit_code, reason, hint",
    [(3, "incomplete", "algún archivo"), (12, "wrong_password", "BACKUP_PASSWORD_FILE")],
)
async def test_a_failed_backup_by_hand_says_what_to_do(
    home: BackupHome, tmp_path: Path, exit_code: int, reason: str, hint: str
) -> None:
    home.plug_in_repository()
    home.fake.script(exits={"backup": exit_code}, says="zz-canary-restic-output")

    code, lines = await _admin("backup")

    assert code == 1
    said = _after_the_database_line(lines)
    assert reason in said
    assert hint in said
    assert "zz-canary" not in said
    assert str(tmp_path) not in said
    assert recorded_success(home.database) is None
    assert not staging_folder().exists()
    assert not db.is_open()


# --- the repository is checked after a backup by hand ---------------------------------------------

_CHECKED = "Repositorio revisado."
_CHECK_FAILED = (
    "El repositorio del disco de respaldo no pasó la revisión: vuelve a conectar el disco y repite. "
    "Si sigue así, usa otro disco."
)
_UNFINISHED = "No se pudo terminar la revisión del repositorio"
_CHECK_INTERRUPTED = (
    "Revisión del repositorio interrumpida: el respaldo ya quedó guardado. Espera a que termine "
    "el paso en curso y no desconectes el disco."
)


async def test_a_backup_by_hand_checks_the_repository(home: BackupHome) -> None:
    code, lines = await _admin("backup")

    assert code == 0
    assert home.fake.commands()[-1] == "check"
    said = _after_the_database_line(lines)
    assert said.index("Respaldo guardado") < said.index(_CHECKED)


async def test_a_repository_that_fails_the_check_is_said_after_the_saved_backup(
    home: BackupHome, tmp_path: Path
) -> None:
    home.plug_in_repository()
    home.fake.script(exits={"check": 1}, says="zz-canary-restic-output")

    code, lines = await _admin("backup")

    assert code == 1
    said = _after_the_database_line(lines)
    assert said.index("Respaldo guardado") < said.index(_CHECK_FAILED)
    assert _CHECKED not in said
    assert "No se hizo el respaldo" not in said
    assert "zz-canary" not in said
    assert str(tmp_path) not in said
    assert recorded_success(home.database) == instant_text(NOW)


@pytest.mark.parametrize("cut", ["too slow", "locked"])
async def test_a_check_that_does_not_end_keeps_the_report_of_the_backup(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    home.plug_in_repository()
    if cut == "too slow":
        monkeypatch.setattr(restic, "_TIMEOUT_S", 10.0)
        home.fake.script(sleep_on="check", sleep_s=13)
    else:
        home.fake.script(exits={"check": 11})

    code, lines = await _admin("backup")

    assert code == 1
    said = _after_the_database_line(lines)
    assert said.index("Respaldo guardado") < said.index(_UNFINISHED)
    assert "usa otro disco" not in said
    assert "No se hizo el respaldo" not in said


async def test_a_check_cut_by_hand_keeps_the_report_and_the_lock(home: BackupHome) -> None:
    home.plug_in_repository()
    home.fake.script(sleep_on="check", sleep_s=6)
    lines: list[str] = []
    running = asyncio.ensure_future(
        run_admin_command(
            AdminRequest(command="backup"),
            read_text=_nobody,
            read_secret=_nobody,
            write_text=lines.append,
            now=instant_text(NOW),
        )
    )
    async with asyncio.timeout(60):
        while "check" not in home.fake.commands():
            await asyncio.sleep(0.05)
    with pytest.raises(BackupError):
        async with backup_lock():  # the check is under the backup's lock
            pytest.fail("the lock was free")

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    said = _after_the_database_line(lines)
    assert "Respaldo guardado" in said
    assert _CHECK_INTERRUPTED in said
    assert "Respaldo interrumpido" not in said


async def test_the_other_backups_do_not_check_the_repository(home: BackupHome) -> None:
    await db.open_db()
    try:
        await run.run_backup(now=NOW, create_repository=True)
    finally:
        await db.close_db()

    assert "check" not in home.fake.commands()


async def test_admin_backup_with_the_drive_unplugged_says_so(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "backup_repository", tmp_path / "unplugged" / "iroko-backups")

    code, lines = await _admin("backup")

    assert code == 1
    said = _after_the_database_line(lines)
    assert "repository_missing" in said
    assert "conecta el disco" in said
    assert "init" not in home.fake.commands()


def test_a_probe_that_times_out_counts_as_a_server_that_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that takes the connection and is slow to answer must not be backed up under."""
    monkeypatch.setattr(admin_cli, "_PROBE_TIMEOUT_S", 0.3)
    with socket.socket() as listening:  # accepts the connection, never answers
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        monkeypatch.setattr(settings, "server_port", listening.getsockname()[1])
        assert admin_cli._server_answers() is True
    # Nothing listens now; on Windows that too ends in a (connection) timeout.
    assert admin_cli._server_answers() is False


async def test_admin_backup_says_it_started_before_it_touches_anything(
    home: BackupHome,
) -> None:
    home.plug_in_repository()

    code, lines = await _admin("backup")

    assert code == 0
    assert lines[1] == _STARTING


async def test_an_interrupted_backup_by_hand_says_so_at_once_and_waits(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.plug_in_repository()
    started, release = threading.Event(), threading.Event()
    real = restic._run

    def held(
        config: restic.ResticConfig,
        args: Sequence[str],
        failures: Mapping[int, BackupFailure],
    ) -> str:
        if args[0] == "backup":
            started.set()
            assert release.wait(30)
        return real(config, args, failures)

    monkeypatch.setattr(restic, "_run", held)
    lines: list[str] = []
    command = asyncio.create_task(
        run_admin_command(
            AdminRequest(command="backup"),
            read_text=_nobody,
            read_secret=_nobody,
            write_text=lines.append,
            now=instant_text(NOW),
        )
    )
    assert await asyncio.to_thread(started.wait, 30)
    try:
        command.cancel()  # what the first Ctrl+C does
        await asyncio.sleep(0.2)
        assert not command.done()
        assert "Respaldo interrumpido" in lines[-1]
        assert "no desconectes el disco" in lines[-1]
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await command

    assert not staging_folder().exists()
    assert not db.is_open()


async def test_another_command_on_an_older_database_says_to_start_the_server_once(
    home: BackupHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.database.unlink()
    await make_database(monkeypatch, version=26)

    code, lines = await _admin("health")

    assert code == 1
    said = _after_the_database_line(lines)
    assert "no está en la última versión" in said
    assert "arranca el servidor una vez" in said
    assert "setup-personal" not in said  # that one migrates with no backup
    assert schema_version(home.database) == 26


async def test_another_command_on_a_newer_database_says_to_update_the_server(
    home: BackupHome,
) -> None:
    with closing(sqlite3.connect(home.database)) as connection:
        connection.execute(f"PRAGMA user_version = {db.latest_schema_version() + 1}")

    code, lines = await _admin("health")

    assert code == 1
    said = _after_the_database_line(lines)
    assert "más nueva que este programa: actualiza el servidor" in said
    assert "run-server" not in said  # starting it would not help


# --- the line of `iroko-admin health` ------------------------------------------------------------


@pytest.mark.parametrize(
    "age, line",
    [
        (None, "Último respaldo: nunca"),
        (timedelta(days=5, hours=2), "Último respaldo: hace 5 días"),
        (timedelta(days=1), "Último respaldo: hace 1 día"),
        (timedelta(hours=3), "Último respaldo: hace 0 días"),
        (timedelta(hours=-1), _UNTRUSTED_DATE),
        (timedelta(days=-40), _UNTRUSTED_DATE),
    ],
)
async def test_health_says_when_the_last_backup_was(
    home: BackupHome, age: timedelta | None, line: str
) -> None:
    if age is not None:
        await db.open_db()
        await set_flag("backup_last_ok_at", instant_text(NOW - age))
        await db.close_db()

    code, lines = await _admin("health")

    assert code == 0
    assert lines[-1] == line
    assert home.fake.calls() == []
