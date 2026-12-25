"""The one door to restic and the backup settings (Plan 0097 D-1, D-11).

The "restic" run here is ``tests/support/fake_restic.py``, started as a real child process.
Invented canaries only.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import sys
import traceback
from typing import TYPE_CHECKING

from pydantic import ValidationError
import pytest
from server.backup import restic
from server.backup.restic import ResticConfig
from server.exceptions import BackupError, BackupFailure
from server.settings import Settings, settings

from tests.support.fake_restic import FakeRestic

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = pytest.mark.integration

_PASSWORD_CANARY = "canario-clave-7Q2X"  # noqa: S105 - invented  # pragma: allowlist secret
_SAID_CANARY = "canario-salida-7Q2X"


@pytest.fixture
def fake(tmp_path: Path) -> FakeRestic:
    return FakeRestic(tmp_path)


@pytest.fixture
def config(tmp_path: Path, fake: FakeRestic) -> ResticConfig:
    password_file = tmp_path / "password.txt"
    password_file.write_text(_PASSWORD_CANARY, encoding="utf-8")
    (tmp_path / "usb").mkdir()  # the drive is there; the repository is not, until it is created
    return ResticConfig(fake.executable, tmp_path / "usb" / "repo", password_file)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    folder = tmp_path / "data" / "staging"
    folder.mkdir(parents=True)
    (folder / "one.txt").write_text("zzuno", encoding="utf-8")
    return folder


async def _refused(action: Awaitable[object]) -> BackupError:
    with pytest.raises(BackupError) as caught:
        await action
    return caught.value


@pytest.mark.parametrize(
    "code,reason",
    [
        (1, BackupFailure.FAILED),
        (99, BackupFailure.FAILED),
        (3, BackupFailure.INCOMPLETE),
        (10, BackupFailure.REPOSITORY_MISSING),
        (11, BackupFailure.REPOSITORY_LOCKED),
        (12, BackupFailure.WRONG_PASSWORD),
    ],
)
async def test_only_exit_zero_is_success(
    config: ResticConfig, fake: FakeRestic, source: Path, code: int, reason: BackupFailure
) -> None:
    await restic.ensure_repository(config)
    fake.script(exits={"backup": code})

    assert (await _refused(restic.save(config, [source]))).reason is reason


async def test_save_never_creates_a_repository(
    config: ResticConfig, fake: FakeRestic, source: Path
) -> None:
    error = await _refused(restic.save(config, [source]))

    assert error.reason is BackupFailure.REPOSITORY_MISSING
    assert "init" not in fake.commands()
    assert not config.repository.exists()


async def test_a_missing_program_and_an_old_one_are_told_apart(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path
) -> None:
    absent = ResticConfig(str(tmp_path / "no-restic"), config.repository, config.password_file)
    assert (await _refused(restic.verify(absent))).reason is BackupFailure.RESTIC_MISSING

    fake.script(version_output="restic 0.17.0 compiled with go1.23.1 on linux/amd64\n")
    assert (await _refused(restic.verify(config))).reason is BackupFailure.RESTIC_TOO_OLD
    assert fake.commands() == ["version"]

    fake.script(version_output="restic 0.17.1 compiled with go1.23.1 on linux/amd64\n")
    assert await restic.ensure_repository(config) is True


@pytest.mark.parametrize(
    "output,reason",
    [
        ('{"message_type":"version","version":"0.20.0","go_version":"go1.25"}\n', None),
        ('{"message_type":"version","version":"0.16.4"}\n', BackupFailure.RESTIC_TOO_OLD),
        ("something else\n", BackupFailure.FAILED),
    ],
)
async def test_the_version_is_read_from_either_shape(
    config: ResticConfig, fake: FakeRestic, output: str, reason: BackupFailure | None
) -> None:
    fake.script(version_output=output)

    if reason is None:
        assert await restic.ensure_repository(config) is True
    else:
        assert (await _refused(restic.ensure_repository(config))).reason is reason


async def test_the_password_never_appears(
    config: ResticConfig,
    fake: FakeRestic,
    source: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await restic.ensure_repository(config)
    await restic.save(config, [source])
    # restic itself could echo something private: none of its output may travel on.
    fake.script(exits={"backup": 1}, says=f"{_PASSWORD_CANARY} {_SAID_CANARY}")

    error = await _refused(restic.save(config, [source]))

    shown = "".join(traceback.format_exception(error)) + repr(error)
    everything = shown + caplog.text + repr([call.args for call in fake.calls()])
    assert _PASSWORD_CANARY not in everything
    assert _SAID_CANARY not in shown + caplog.text


async def test_restic_is_given_only_what_it_needs(
    config: ResticConfig, fake: FakeRestic, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESTIC_PASSWORD", "another-password")
    monkeypatch.setenv("RESTIC_PASSWORD_COMMAND", "another-command")
    monkeypatch.setenv("RESTIC_REPOSITORY", "another-repository")
    monkeypatch.setenv("CANARY_HOUSEHOLD_SETTING", "zz")
    await restic.ensure_repository(config)

    await restic.save(config, [source])

    for call in fake.calls():
        assert "--no-cache" in call.args
        assert "--json" in call.args
        assert {name for name in call.env_names if name.startswith("RESTIC_")} == {
            "RESTIC_REPOSITORY",
            "RESTIC_PASSWORD_FILE",
        }
        assert call.restic_values == {
            "RESTIC_REPOSITORY": str(config.repository),
            "RESTIC_PASSWORD_FILE": str(config.password_file),
        }
        assert "CANARY_HOUSEHOLD_SETTING" not in call.env_names


async def test_ensure_repository_creates_it_once(config: ResticConfig, fake: FakeRestic) -> None:
    assert await restic.ensure_repository(config) is True
    assert await restic.ensure_repository(config) is False

    assert fake.commands().count("init") == 1


async def test_a_wrong_password_never_creates_a_repository(
    config: ResticConfig, fake: FakeRestic
) -> None:
    fake.script(exits={"cat": 12})

    error = await _refused(restic.ensure_repository(config))

    assert error.reason is BackupFailure.WRONG_PASSWORD
    assert "init" not in fake.commands()


async def test_save_tags_the_snapshot_and_returns_its_id(
    config: ResticConfig, fake: FakeRestic, source: Path
) -> None:
    await restic.ensure_repository(config)

    snapshot_id = await restic.save(config, [source])

    [listed] = await restic.list_snapshots(config)
    await restic.fetch(config, "latest", source.parent / "out")
    assert listed.id == snapshot_id
    for command in ("backup", "snapshots", "restore"):
        args = next(call.args for call in fake.calls() if call.command == command)
        assert args[args.index("--tag") :][:2] == ("--tag", "iroko")
        assert args[args.index("--host") :][:2] == ("--host", "iroko")
    backup = next(call for call in fake.calls() if call.command == "backup")
    assert backup.args[-1] == str(source)


async def test_snapshots_come_newest_first(config: ResticConfig, source: Path) -> None:
    await restic.ensure_repository(config)
    assert await restic.list_snapshots(config) == ()
    first = await restic.save(config, [source])
    second = await restic.save(config, [source])

    listed = await restic.list_snapshots(config)

    assert [snapshot.id for snapshot in listed] == [second, first]
    assert listed[0].taken_at.isoformat() == "2026-12-24T10:01:00.123456-03:00"


@pytest.mark.parametrize("wanted", ["latest", "short"])
async def test_fetch_restores_and_verifies(
    config: ResticConfig, fake: FakeRestic, source: Path, tmp_path: Path, wanted: str
) -> None:
    await restic.ensure_repository(config)
    snapshot_id = await restic.save(config, [source])

    await restic.fetch(config, snapshot_id[:8] if wanted == "short" else wanted, tmp_path / "out")

    [restored] = (tmp_path / "out").rglob("one.txt")
    assert restored.read_text(encoding="utf-8") == "zzuno"
    assert "--verify" in fake.calls()[-1].args


@pytest.mark.parametrize(
    "snapshot", ["", "--target", "-v", "latest:data", "1234567", "abcdef12 --x", "ABCDEF12"]
)
async def test_fetch_refuses_what_is_not_a_snapshot_id(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path, snapshot: str
) -> None:
    error = await _refused(restic.fetch(config, snapshot, tmp_path / "out"))

    assert error.reason is BackupFailure.FAILED
    assert fake.calls() == []


async def test_verify_reads_the_saved_data(config: ResticConfig, fake: FakeRestic) -> None:
    await restic.ensure_repository(config)

    await restic.verify(config)

    assert fake.commands()[-1] == "check"
    assert "--read-data" in fake.calls()[-1].args  # without it only the files' presence is checked


async def test_a_restic_that_never_ends_is_stopped(
    config: ResticConfig, fake: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restic, "_TIMEOUT_S", 0.5)
    fake.script(sleep_s=2, says=_SAID_CANARY)

    error = await _refused(restic.verify(config))

    assert error.reason is BackupFailure.FAILED
    assert error.__cause__ is None


# ---------------------------------------------------------------- the drive and the program


@pytest.mark.parametrize("where", ["no-parent", "no-drive"])
async def test_a_repository_is_never_created_where_the_drive_is_not(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path, where: str
) -> None:
    repository = tmp_path / "not-mounted" / "repo" if where == "no-parent" else _absent_drive()
    away = ResticConfig(config.executable, repository, config.password_file)

    error = await _refused(restic.ensure_repository(away))

    assert error.reason is BackupFailure.REPOSITORY_MISSING
    assert "init" not in fake.commands()
    assert not repository.parent.exists()


async def test_a_drive_that_cannot_be_read_is_a_missing_repository(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.is_dir

    def is_dir(self: Path) -> bool:
        if self == config.repository.parent:
            raise OSError(21, "the device is not ready", str(self))
        return real(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)

    error = await _refused(restic.ensure_repository(config))

    assert error.reason is BackupFailure.REPOSITORY_MISSING
    assert error.__cause__ is None
    assert error.__suppress_context__
    assert str(tmp_path) not in "".join(traceback.format_exception(error))
    assert "init" not in fake.commands()


async def test_a_repository_at_the_root_of_a_drive_can_be_created(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path
) -> None:
    fake.script(exits={"cat": 10, "init": 0})  # scripted: nothing is written at the root
    at_the_root = ResticConfig(config.executable, Path(tmp_path.anchor), config.password_file)

    assert await restic.ensure_repository(at_the_root) is True

    assert fake.commands()[-1] == "init"


def _plant(folder: Path, marker: Path) -> None:
    """Put something called restic in ``folder``; running it must never happen."""
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        (folder / "restic.cmd").write_text(f'@echo ran> "{marker}"\r\n', encoding="utf-8")
        # A real program too: CreateProcess looks in the working folder for `restic.exe`.
        shutil.copyfile(
            Path(os.environ["SYSTEMROOT"]) / "System32" / "where.exe", folder / "restic.exe"
        )
    else:
        planted = folder / "restic"
        planted.write_text(f'#!/bin/sh\ntouch "{marker}"\n', encoding="utf-8")
        planted.chmod(0o755)


def _named(config: ResticConfig, executable: str) -> ResticConfig:
    return ResticConfig(executable, config.repository, config.password_file)


async def test_a_program_in_the_working_folder_is_never_run(
    config: ResticConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    working, marker = tmp_path / "working", tmp_path / "ran.txt"
    _plant(working, marker)
    _plant(working / "relative", marker)
    monkeypatch.chdir(working)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative"]))

    error = await _refused(restic.verify(_named(config, "restic")))

    assert error.reason is BackupFailure.RESTIC_MISSING
    assert not marker.exists()


async def test_a_bare_name_is_found_in_the_folders_of_path(
    config: ResticConfig, fake: FakeRestic, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    working = tmp_path / "working"
    _plant(working, tmp_path / "ran.txt")
    monkeypatch.chdir(working)
    monkeypatch.setenv("PATH", os.pathsep.join(["", str(Path(fake.executable).parent)]))

    assert await restic.ensure_repository(_named(config, "restic")) is True

    assert not (tmp_path / "ran.txt").exists()


@pytest.mark.parametrize("executable", ["", "relative/restic", "./restic"])
async def test_a_program_with_a_relative_folder_is_refused(
    config: ResticConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executable: str
) -> None:
    _plant(tmp_path / "working", tmp_path / "ran.txt")
    _plant(tmp_path / "working" / "relative", tmp_path / "ran.txt")
    monkeypatch.chdir(tmp_path / "working")

    error = await _refused(restic.verify(_named(config, executable)))

    assert error.reason is BackupFailure.RESTIC_MISSING
    assert not (tmp_path / "ran.txt").exists()


async def test_a_program_that_cannot_be_started_is_not_called_missing(
    config: ResticConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "zz-canary-folder"
    folder.mkdir()

    error = await _refused(restic.verify(_named(config, str(folder))))

    assert error.reason is BackupFailure.FAILED
    assert "PermissionError" in caplog.text
    assert "zz-canary" not in caplog.text


# ---------------------------------------------------------------- settings and the configuration


def _absent_drive() -> Path:
    """A folder on a drive (or a mount) that is not there."""
    if sys.platform != "win32":
        return Path("/media/canary-absent-usb/repo")
    letter = next(letter for letter in "QRSTUVWXYZ" if not Path(f"{letter}:/").exists())
    return Path(f"{letter}:/canary/repo")


def _paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "data": tmp_path / "data",
        "repo": tmp_path / "usb" / "repo",
        "password": tmp_path / "password.txt",
        "documents": tmp_path / "documents",
        "outside": tmp_path.parent / "password.txt",
    }


type Place = Callable[[dict[str, Path]], tuple[Path | None, Path | None]]

_REFUSED: list[tuple[Place, str]] = [
    (lambda p: (None, p["password"]), "BACKUP_REPOSITORY"),
    (lambda p: (p["repo"], None), "BACKUP_PASSWORD_FILE"),
    (lambda p: (p["repo"], p["repo"] / "password.txt"), "BACKUP_PASSWORD_FILE"),
    (lambda p: (p["repo"], p["data"] / "password.txt"), "BACKUP_PASSWORD_FILE"),
    (lambda p: (p["repo"], p["data"] / "x" / ".." / "password.txt"), "BACKUP_PASSWORD_FILE"),
    (lambda p: (p["data"] / "repo", p["password"]), "BACKUP_REPOSITORY"),
    (lambda p: (p["data"], p["password"]), "BACKUP_REPOSITORY"),
    (lambda p: (p["repo"] / ".." / ".." / "data" / "repo", p["password"]), "BACKUP_REPOSITORY"),
    (lambda p: (p["data"].parent, p["outside"]), "BACKUP_REPOSITORY must not contain"),
    (
        lambda p: (p["documents"] / "repo", p["password"]),
        "BACKUP_REPOSITORY must not be inside DOC",
    ),
    (lambda p: (Path("usb/repo"), p["password"]), "BACKUP_REPOSITORY must be an absolute"),
    (lambda p: (p["repo"], Path("password.txt")), "BACKUP_PASSWORD_FILE must be an absolute"),
]


def _settings(tmp_path: Path, *, enabled: bool, repository: object, password: object) -> Settings:
    return Settings(
        brain_db_path=tmp_path / "data" / "omnibot.db",
        documents_dir=tmp_path / "documents",
        backup_enabled=enabled,
        backup_repository=repository,  # type: ignore[arg-type]  # the .env text is validated
        backup_password_file=password,  # type: ignore[arg-type]  # the .env text is validated
    )


@pytest.mark.parametrize("place,setting", _REFUSED)
def test_enabled_backups_need_both_paths_well_placed(
    tmp_path: Path, place: Place, setting: str
) -> None:
    repository, password = place(_paths(tmp_path))

    with pytest.raises(ValidationError) as caught:
        _settings(tmp_path, enabled=True, repository=repository, password=password)

    assert setting in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows paths ignore case")
def test_the_inside_check_ignores_case_on_windows(tmp_path: Path) -> None:
    repository = Path(str(tmp_path / "data" / "repo").upper())

    with pytest.raises(ValidationError, match="BACKUP_REPOSITORY"):
        _settings(tmp_path, enabled=True, repository=repository, password=tmp_path / "p.txt")


@pytest.mark.parametrize("place,setting", _REFUSED)
def test_the_switch_off_always_lets_the_server_start(
    tmp_path: Path, place: Place, setting: str
) -> None:
    repository, password = place(_paths(tmp_path))

    _settings(tmp_path, enabled=False, repository=repository, password=password)


def test_empty_backup_paths_are_unset(tmp_path: Path) -> None:
    empty = _settings(tmp_path, enabled=False, repository="", password="")

    assert empty.backup_repository is None
    assert empty.backup_password_file is None


def test_a_missing_password_file_is_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    paths = _paths(tmp_path)
    monkeypatch.setattr(settings, "brain_db_path", paths["data"] / "omnibot.db")
    monkeypatch.setattr(settings, "backup_repository", paths["repo"])
    monkeypatch.setattr(settings, "backup_password_file", paths["password"])

    with pytest.raises(BackupError) as caught:
        restic.config_from_settings()

    assert caught.value.reason is BackupFailure.NOT_CONFIGURED
    assert "BACKUP_PASSWORD_FILE" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_an_unplugged_drive_is_not_a_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _absent_drive()
    password = tmp_path / "password.txt"
    password.write_text(_PASSWORD_CANARY, encoding="utf-8")
    _settings(tmp_path, enabled=True, repository=repository, password=password)
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "data" / "omnibot.db")
    monkeypatch.setattr(settings, "backup_repository", repository)
    monkeypatch.setattr(settings, "backup_password_file", password)

    assert restic.config_from_settings().repository == repository.absolute()


def test_the_configuration_is_built_with_the_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    paths["password"].write_text(_PASSWORD_CANARY, encoding="utf-8")
    monkeypatch.setattr(settings, "brain_db_path", paths["data"] / "omnibot.db")
    monkeypatch.setattr(settings, "backup_enabled", False)
    monkeypatch.setattr(settings, "backup_repository", paths["repo"])
    monkeypatch.setattr(settings, "backup_password_file", paths["password"])
    monkeypatch.setattr(settings, "restic_executable", "canary-restic")

    assert restic.config_from_settings() == ResticConfig(
        "canary-restic", paths["repo"], paths["password"]
    )


@pytest.mark.parametrize("place,setting", _REFUSED)
def test_a_badly_placed_configuration_is_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: Place, setting: str
) -> None:
    paths = _paths(tmp_path)
    repository, password = place(paths)
    monkeypatch.setattr(settings, "documents_dir", paths["documents"])
    monkeypatch.setattr(settings, "brain_db_path", paths["data"] / "omnibot.db")
    monkeypatch.setattr(settings, "backup_repository", repository)
    monkeypatch.setattr(settings, "backup_password_file", password)

    with pytest.raises(BackupError) as caught:
        restic.config_from_settings()

    assert caught.value.reason is BackupFailure.NOT_CONFIGURED
