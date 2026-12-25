"""One backup or restore at a time, across processes (Plan 0097).

Two processes must never share the staging folder or the data being replaced: the running
server's daily backup and a command started beside it, or a backup and a restore. The lock is
SQLite's own exclusive transaction on a small file apart, so the operating system gives it back
when its holder dies, on Windows and on Linux, with no new dependency.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import sqlite3
from typing import TYPE_CHECKING, Final

from server.exceptions import BackupError, BackupFailure
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

__all__ = ["backup_lock", "held_elsewhere", "lock_file"]

logger = logging.getLogger(__name__)

_LOCK_FILENAME: Final = "backup.lock"


def lock_file() -> Path:
    """The lock of the configured database: ``backups/backup.lock`` beside it."""
    return settings.brain_db_path.parent / "backups" / _LOCK_FILENAME


def _acquire(path: Path) -> sqlite3.Connection:
    """Take the lock now; closing the returned connection gives it back.

    Raises:
        BackupError: ``busy`` or ``failed``.
    """
    connection: sqlite3.Connection | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=0, isolation_level=None)
        connection.execute("BEGIN EXCLUSIVE")
        # A file that cannot be written is opened read-only, and then BEGIN EXCLUSIVE keeps
        # nobody out: only a write proves the lock. Closing the connection rolls it back.
        connection.execute("PRAGMA user_version = 1")
    except (OSError, sqlite3.Error) as exc:
        if connection is not None:
            connection.close()
        busy = isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorname.startswith(
            "SQLITE_BUSY"
        )
        if not busy:
            logger.warning("Backup lock not taken (%s)", type(exc).__name__)  # no path
        raise BackupError(BackupFailure.BUSY if busy else BackupFailure.FAILED) from None
    return connection


def held_elsewhere() -> bool:
    """Whether a backup or a restore holds the lock now.

    With no lock file there is no holder, and none is made just to look.
    """
    path = lock_file()
    if not path.is_file():
        return False
    try:
        _acquire(path).close()
    except BackupError as exc:
        return exc.reason is BackupFailure.BUSY
    return False


@asynccontextmanager
async def backup_lock() -> AsyncIterator[None]:
    """Hold the one backup-or-restore lock; refuse at once when it is taken, never wait.

    Not reentrant: a second attempt is refused, in this process as in another. Taking and
    releasing it never awaits (a local file, microseconds), so a cancellation cannot leave it
    half taken. A holder must not leave the block while a worker thread of its own still reads
    or writes the data (see :mod:`server.backup.workers`).

    Raises:
        BackupError: ``busy`` when another holder has it; ``failed`` when the lock file cannot
            be made or opened.
    """
    connection = _acquire(lock_file())
    try:
        yield
    finally:
        connection.close()
