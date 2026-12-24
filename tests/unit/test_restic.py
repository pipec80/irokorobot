"""The one door to restic and the backup settings (Plan 0097 D-1, D-11).

The "restic" run here is ``tests/support/fake_restic.py``, started as a real child process.
Invented canaries only.
"""

from __future__ import annotations

import logging
from pathlib import Path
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
    assert listed.id == snapshot_id
    backup = next(call for call in fake.calls() if call.command == "backup")
    assert backup.args[backup.args.index("--tag") :][:2] == ("--tag", "iroko")
    assert backup.args[backup.args.index("--host") :][:2] == ("--host", "iroko")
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


async def test_verify_runs_the_check(config: ResticConfig, fake: FakeRestic) -> None:
    await restic.ensure_repository(config)

    await restic.verify(config)

    assert fake.commands()[-1] == "check"


async def test_a_restic_that_never_ends_is_stopped(
    config: ResticConfig, fake: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restic, "_TIMEOUT_S", 0.5)
    fake.script(sleep_s=2, says=_SAID_CANARY)

    error = await _refused(restic.verify(config))

    assert error.reason is BackupFailure.FAILED
    assert error.__cause__ is None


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
]


def _settings(tmp_path: Path, *, enabled: bool, repository: object, password: object) -> Settings:
    return Settings(
        brain_db_path=tmp_path / "data" / "omnibot.db",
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


def test_an_unplugged_drive_is_not_a_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _absent_drive()
    password = tmp_path / "password.txt"
    _settings(tmp_path, enabled=True, repository=repository, password=password)
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "data" / "omnibot.db")
    monkeypatch.setattr(settings, "backup_repository", repository)
    monkeypatch.setattr(settings, "backup_password_file", password)

    assert restic.config_from_settings().repository == repository.absolute()


def test_the_configuration_is_built_with_the_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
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
    monkeypatch.setattr(settings, "brain_db_path", paths["data"] / "omnibot.db")
    monkeypatch.setattr(settings, "backup_repository", repository)
    monkeypatch.setattr(settings, "backup_password_file", password)

    with pytest.raises(BackupError) as caught:
        restic.config_from_settings()

    assert caught.value.reason is BackupFailure.NOT_CONFIGURED
