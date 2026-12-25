"""The one door to restic (Plan 0097 D-1).

Only this module starts it: an argument list, no shell, and the repository and the **path** of the
password file in the environment. No password is read, logged, asked for or stored, and what
restic prints is never logged nor put in an exception, since it names the household's files. Exit
code 0 is the only success.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Final

from server.backup.workers import in_thread
from server.exceptions import BackupError, BackupFailure
from server.settings import checked_backup_paths, settings

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "ResticConfig",
    "Snapshot",
    "config_from_settings",
    "ensure_repository",
    "fetch",
    "list_snapshots",
    "save",
    "verify",
]

logger = logging.getLogger(__name__)

# The first version whose exit codes tell a wrong password (12) from any other error.
_MINIMUM_VERSION: Final = (0, 17, 1)
_EXIT_FAILURES: Final = {
    3: BackupFailure.INCOMPLETE,
    10: BackupFailure.REPOSITORY_MISSING,
    11: BackupFailure.REPOSITORY_LOCKED,
    12: BackupFailure.WRONG_PASSWORD,
}
# `restic check` ends with 1 when it looked and found the repository wrong.
_CHECK_FAILURES: Final = {**_EXIT_FAILURES, 1: BackupFailure.CHECK_FAILED}
# Far above what the household data needs on a USB drive (seconds to minutes): it exists so that
# a restic stuck on a failing drive ends some day, and the next try can run.
_TIMEOUT_S: Final = 3600.0
# What marks our snapshots; `latest` must never pick another program's.
_OWN_SNAPSHOTS: Final = ("--tag", "iroko", "--host", "iroko")
# A short or a full id: nothing that restic could read as an option or as `id:subfolder`.
_SNAPSHOT_ID: Final = re.compile(r"latest|[0-9a-f]{8,64}")
# `restic 0.17.1 compiled with ...`, or `"version":"0.17.1"` from a restic that answers in JSON.
_VERSION: Final = re.compile(r'(?:restic |"version":\s*")(\d+)\.(\d+)\.(\d+)')
# restic writes nine fraction digits; `datetime` takes six.
_NANOSECONDS: Final = re.compile(r"(?<=\.\d{6})\d+")
# What restic needs to run on Windows and on Linux. Nothing else travels: no other RESTIC_*
# variable can win over the password file, and no setting of the household reaches the child.
_KEPT_ENVIRONMENT: Final = (
    "PATH",
    "SystemRoot",
    "SystemDrive",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "LOCALAPPDATA",
)
# No console window flashes up on Windows for the daily backup.
if sys.platform == "win32":
    _NO_WINDOW: Final = subprocess.CREATE_NO_WINDOW
else:
    _NO_WINDOW: Final = 0


@dataclass(frozen=True)
class ResticConfig:
    """Which restic to run, on which repository, with which password file."""

    executable: str
    repository: Path
    password_file: Path


@dataclass(frozen=True)
class Snapshot:
    """One snapshot of the repository."""

    id: str
    taken_at: datetime


def _is_there(password_file: Path) -> bool:
    try:
        return password_file.is_file()
    except OSError:
        return False


def config_from_settings() -> ResticConfig:
    """Build the configuration from the settings, with ``BACKUP_ENABLED`` on or off.

    Returns:
        The configuration, with absolute paths.

    Raises:
        BackupError: ``not_configured``, when a path is unset or badly placed, or the password
            file is not there.
    """
    try:
        repository, password_file = checked_backup_paths(
            settings.backup_repository,
            settings.backup_password_file,
            settings.brain_db_path,
            settings.documents_dir,
        )
    except ValueError as exc:
        logger.warning("Backups are not configured: %s", exc)  # names a setting, never a path
        raise BackupError(BackupFailure.NOT_CONFIGURED) from exc
    # Before any restic call: without it restic fails in words that point at the drive.
    if not _is_there(password_file):
        logger.warning("Backups are not configured: BACKUP_PASSWORD_FILE is not a file")
        raise BackupError(BackupFailure.NOT_CONFIGURED)
    return ResticConfig(settings.restic_executable, repository, password_file)


def _environment(config: ResticConfig) -> dict[str, str]:
    kept = {name: os.environ[name] for name in _KEPT_ENVIRONMENT if name in os.environ}
    return {
        **kept,
        "RESTIC_REPOSITORY": str(config.repository),
        "RESTIC_PASSWORD_FILE": str(config.password_file),
    }


def _program(executable: str) -> str:
    """The absolute path of the restic to start.

    Windows looks in the working folder before PATH, so a bare name is looked up here, in the
    absolute folders of PATH and nowhere else.

    Raises:
        BackupError: ``restic_missing``: not found in PATH, or a path that is not absolute.
    """
    if executable and Path(executable).name == executable:
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            folder = Path(entry.strip('"'))
            if not folder.is_absolute():
                continue  # "", "." and relative entries mean the working folder
            found = shutil.which(str(folder / executable))
            if found is not None:
                return found
    elif Path(executable).is_absolute():
        return executable
    raise BackupError(BackupFailure.RESTIC_MISSING)


def _run(config: ResticConfig, args: Sequence[str], failures: Mapping[int, BackupFailure]) -> str:
    """Run one restic command to its end and return what it printed; blocking.

    Raises:
        BackupError: If it cannot be started, does not end in time or exits other than 0.
    """
    program = _program(config.executable)
    # `from None` below: those errors carry paths, and a timeout carries restic's output.
    try:
        done = subprocess.run(  # noqa: S603 - the configured program, an argument list, no shell
            [program, "--no-cache", "--json", *args],
            env=_environment(config),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_S,
            check=False,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError:
        raise BackupError(BackupFailure.RESTIC_MISSING) from None
    except OSError as exc:  # there, but not startable: refused, or not a program
        logger.warning("restic %s could not be started (%s)", args[0], type(exc).__name__)
        raise BackupError(BackupFailure.FAILED) from None
    except subprocess.TimeoutExpired:
        logger.warning("restic %s did not end in time", args[0])
        raise BackupError(BackupFailure.FAILED) from None
    if done.returncode != 0:
        logger.info("restic %s ended with exit code %d", args[0], done.returncode)
        raise BackupError(failures.get(done.returncode, BackupFailure.FAILED))
    return done.stdout


async def _call(
    config: ResticConfig, *args: str, failures: Mapping[int, BackupFailure] = _EXIT_FAILURES
) -> str:
    # Even cancelled, it returns only once restic ended: restic reads or writes the staged data.
    return await in_thread(_run, config, args, failures)


async def _require_version(config: ResticConfig) -> None:
    """Refuse a restic older than the one whose exit codes this module reads."""
    found = _VERSION.search(await _call(config, "version"))
    if found is None:
        raise BackupError(BackupFailure.FAILED)
    if tuple(int(part) for part in found.groups()) < _MINIMUM_VERSION:
        raise BackupError(BackupFailure.RESTIC_TOO_OLD)


def _json(text: str) -> object:
    """The JSON value of ``text``, or ``None`` when it is not JSON."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _summary_id(output: str) -> str:
    """The id in the summary line of ``backup --json``."""
    for line in reversed(output.splitlines()):
        message = _json(line)
        if isinstance(message, dict) and message.get("message_type") == "summary":
            snapshot_id = message.get("snapshot_id")
            if isinstance(snapshot_id, str):
                return snapshot_id
    raise BackupError(BackupFailure.FAILED)


def _snapshot(entry: object) -> Snapshot:
    """One object of ``snapshots --json``."""
    if isinstance(entry, dict):
        snapshot_id, taken = entry.get("id"), entry.get("time")
        if isinstance(snapshot_id, str) and isinstance(taken, str):
            try:
                moment = datetime.fromisoformat(_NANOSECONDS.sub("", taken))
            except ValueError:
                raise BackupError(BackupFailure.FAILED) from None
            return Snapshot(snapshot_id, moment)
    raise BackupError(BackupFailure.FAILED)


async def _is_folder(folder: Path) -> bool:
    """Whether ``folder`` is there to hold a repository.

    Raises:
        BackupError: ``repository_missing``, when the drive cannot even be asked.
    """
    try:
        return await asyncio.to_thread(folder.is_dir)
    except OSError:  # its message names the path
        raise BackupError(BackupFailure.REPOSITORY_MISSING) from None


async def ensure_repository(config: ResticConfig) -> bool:
    """Create the repository when there is none; only a backup asked for by hand does (D-11).

    It is created only in a folder that exists: with the drive unplugged nothing is made. An
    empty mount point (an unmounted disk on Linux) cannot be told from the drive, so there the
    repository would be made on the system disk.

    Args:
        config: The configuration.

    Returns:
        ``True`` when it created the repository.

    Raises:
        BackupError: If restic fails in any way other than "there is no repository", or
            ``repository_missing`` when the folder that would hold it does not exist.
    """
    await _require_version(config)
    try:
        await _call(config, "cat", "config")
    except BackupError as exc:
        if exc.reason is not BackupFailure.REPOSITORY_MISSING:
            raise
        if not await _is_folder(config.repository.parent):
            raise
        await _call(config, "init")
        return True
    return False


async def save(config: ResticConfig, paths: Sequence[Path]) -> str:
    """Save ``paths`` as one snapshot; it never creates a repository (D-11).

    Args:
        config: The configuration.
        paths: Absolute files and folders.

    Returns:
        The snapshot id.

    Raises:
        BackupError: If the snapshot was not made, or was made without some file
            (``incomplete``).
    """
    await _require_version(config)
    return _summary_id(await _call(config, "backup", *_OWN_SNAPSHOTS, *map(str, paths)))


async def list_snapshots(config: ResticConfig) -> tuple[Snapshot, ...]:
    """The repository's snapshots of this program, newest first.

    Args:
        config: The configuration.

    Returns:
        The snapshots; empty when there is none.

    Raises:
        BackupError: If restic fails or answers something unreadable.
    """
    await _require_version(config)
    output = await _call(config, "snapshots", *_OWN_SNAPSHOTS)
    if output.strip() == "null":  # some versions say so for an empty repository
        return ()
    listed = _json(output)
    if not isinstance(listed, list):
        raise BackupError(BackupFailure.FAILED)
    return tuple(sorted(map(_snapshot, listed), key=lambda found: found.taken_at, reverse=True))


async def fetch(config: ResticConfig, snapshot: str, target: Path) -> None:
    """Restore a snapshot under ``target`` and have restic verify what it wrote.

    Paths are stored in full, so they come back below ``target`` (``C:\\a`` as ``target/C/a``).
    The ``--tag`` and ``--host`` filters choose only what ``latest`` means: a typed id is
    restored whoever made it, so the caller must validate the manifest of what came back.

    Args:
        config: The configuration.
        snapshot: ``latest``, or the 8 to 64 hexadecimal characters of an id. A person types it,
            so anything else is refused before restic is started.
        target: The folder to restore into.

    Raises:
        BackupError: If the id is not one, or restic fails.
    """
    if _SNAPSHOT_ID.fullmatch(snapshot) is None:
        raise BackupError(BackupFailure.FAILED)
    await _require_version(config)
    await _call(config, "restore", snapshot, *_OWN_SNAPSHOTS, "--target", str(target), "--verify")


async def verify(config: ResticConfig) -> None:
    """Have restic check the repository, reading every saved byte: a drive can lose data in silence.

    Args:
        config: The configuration.

    Raises:
        BackupError: ``check_failed`` when restic found the repository wrong; another reason when
            the check could not be run or did not end.
    """
    await _require_version(config)
    await _call(config, "check", "--read-data", failures=_CHECK_FAILURES)
