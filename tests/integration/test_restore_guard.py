"""While a restore is half way only the restore opens the database (Plan 0097).

Each way in ends with one Spanish line and creates nothing. Canaries only.
"""

from __future__ import annotations

import stat
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.backup import restore as engine, restore_moves, run
from server.backup.lock import backup_lock
from server.exceptions import BrainMemoryError
from server.settings import settings
from server.timestamps import instant_text

from scripts import manage_household_roles, onboard
from server import commission_cli, db, personal_setup, seed_cli
from tests.support.restore_home import NOW, restoring, temporary_home

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration

_LINE = "Hay una restauración a medias: ejecuta `just restore`."


@pytest.fixture
def half_way(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home whose database was moved aside by a restore that was cut."""
    temporary_home(tmp_path, monkeypatch)
    db._conn = None
    settings.brain_db_path.parent.mkdir(parents=True)
    restore_moves.progress_path().write_bytes(b"{}")
    return settings.brain_db_path


async def test_open_db_refuses_and_creates_nothing(half_way: Path) -> None:
    with pytest.raises(BrainMemoryError) as refused:
        await db.open_db()

    assert str(refused.value) == _LINE
    assert not half_way.exists()
    assert not db.is_open()


async def test_the_restore_itself_may_open_it(half_way: Path) -> None:
    await db.open_db(during_restore=True)
    try:
        assert db.is_open()
    finally:
        await db.close_db()


@pytest.mark.parametrize("argv", [[], ["status"]])
def test_setup_personal_says_so(
    half_way: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["personal-setup", *argv])

    with pytest.raises(SystemExit) as ended:
        personal_setup.main()

    assert ended.value.code == 1
    assert capsys.readouterr().out.strip() == _LINE
    assert not half_way.exists()


async def test_seed_import_says_so(half_way: Path, tmp_path: Path) -> None:
    said: list[str] = []

    code = await seed_cli.run_seed_command(
        tmp_path / "zz-canary.toml",
        apply=False,
        replace=False,
        commissioning=None,
        read_text=lambda _: "",
        write_text=said.append,
        now=instant_text(NOW),
    )

    assert code == 1
    assert said[-1] == _LINE
    assert not half_way.exists()


@pytest.mark.parametrize("database", ["moved away", "in place"])
async def test_commission_says_so(half_way: Path, database: str) -> None:
    if database == "in place":
        half_way.write_bytes(b"zz-canary")
    said: list[str] = []

    code = await commission_cli.drive(
        read_text=lambda _: "",
        write_text=said.append,
        face_session=AsyncMock(),
        voice_session=AsyncMock(),
        now=instant_text(NOW),
    )

    assert code == 1
    assert said == [_LINE]
    assert half_way.exists() is (database == "in place")


def test_onboard_says_so(
    half_way: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["onboard"])

    with pytest.raises(SystemExit) as ended:
        onboard.main()

    assert ended.value.code == 1
    assert capsys.readouterr().out.strip() == _LINE
    assert not half_way.exists()


def test_the_role_command_says_so(
    half_way: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["manage_household_roles", "bootstrap-owner", "--person-id", "1"]
    monkeypatch.setattr(sys, "argv", [*argv, "--confirm-person-id", "1"])

    with pytest.raises(SystemExit) as ended:
        manage_household_roles.main()

    assert ended.value.code == 1
    assert capsys.readouterr().out.strip() == _LINE
    assert not half_way.exists()


# --- the fetched copy that a killed restore left ---------------------------------------------------


@pytest.fixture
def left_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy in the clear, with the read-only mark restic puts back."""
    temporary_home(tmp_path, monkeypatch)
    folder = restoring()
    (folder / "data").mkdir(parents=True)
    fetched = folder / "data" / "omnibot.db"
    fetched.write_bytes(b"zz-canary-in-the-clear")
    fetched.chmod(stat.S_IREAD)
    return folder


async def test_the_start_removes_a_fetched_copy(left_behind: Path) -> None:
    await run.remove_leftover_staging()

    assert not left_behind.exists()


async def test_an_admin_command_removes_a_fetched_copy(left_behind: Path) -> None:
    said: list[str] = []

    code = await run_admin_command(
        AdminRequest(command="backup", actor_label="canario"),
        read_text=lambda _: "",
        read_secret=lambda _: "",
        write_text=said.append,
        now=instant_text(NOW),
    )

    assert code == 1  # there is no database here
    assert not left_behind.exists()


async def test_a_copy_of_a_restore_half_way_stays(left_behind: Path) -> None:
    restore_moves.progress_path().write_bytes(b"{}")

    await run.remove_leftover_staging()

    assert left_behind.exists()


async def test_a_copy_of_a_restore_under_way_stays(left_behind: Path) -> None:
    async with backup_lock():
        await run.remove_leftover_staging()

    assert left_behind.exists()


async def test_a_copy_that_cannot_be_removed_is_an_error_line(
    left_behind: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(run, "remove_or_report", AsyncMock(return_value=False))

    await run.remove_leftover_staging()

    assert [r.levelname for r in caplog.records if "backups/restoring" in r.getMessage()] == [
        "ERROR"
    ]
    assert str(left_behind.parent) not in caplog.text
    assert engine.restore_pending() is False
