"""A temporary home for the backup tests (Plan 0097): data folder, USB drive, password file.

Everything lives under the test's ``tmp_path`` and restic is the stand-in of
``tests.support.fake_restic``.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import sqlite3
from typing import TYPE_CHECKING

from server.settings import settings

from server import db
from tests.support.fake_restic import FakeRestic

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


@dataclass(frozen=True)
class BackupHome:
    """Where one test keeps its data and its backups.

    Attributes:
        data: The data folder, holding the database.
        repository: ``BACKUP_REPOSITORY``; its parent is the drive, which exists.
        fake: The stand-in for restic.
    """

    data: Path
    repository: Path
    fake: FakeRestic

    @property
    def database(self) -> Path:
        """The household database of this home."""
        return self.data / "omnibot.db"

    def plug_in_repository(self) -> None:
        """Put an existing repository on the drive, as a ``just backup`` of another day left it."""
        self.repository.mkdir()
        (self.repository / "config").write_text("{}", encoding="utf-8")

    def saved_databases(self) -> list[Path]:
        """The copies of the database that reached the repository."""
        return sorted(self.repository.rglob("omnibot.db"))


def set_up_backup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackupHome:
    """Point the settings at a temporary home with a drive plugged in and no repository yet."""
    drive = tmp_path / "usb"
    drive.mkdir()
    password_file = tmp_path / "secrets" / "restic.txt"
    password_file.parent.mkdir()
    password_file.write_text("canary", encoding="utf-8")
    home = BackupHome(
        data=tmp_path / "data",
        repository=drive / "iroko-backups",
        fake=FakeRestic(tmp_path),
    )
    monkeypatch.setattr(settings, "brain_db_path", home.database)
    monkeypatch.setattr(settings, "documents_dir", home.data / "documents")
    monkeypatch.setattr(settings, "backup_repository", home.repository)
    monkeypatch.setattr(settings, "backup_password_file", password_file)
    monkeypatch.setattr(settings, "restic_executable", home.fake.executable)
    return home


async def make_database(monkeypatch: pytest.MonkeyPatch, *, version: int | None = None) -> None:
    """Create the database of the configured home and close it.

    Args:
        monkeypatch: To cut the migration list short.
        version: The schema version to stop at; the latest when ``None``.
    """
    with monkeypatch.context() as patch:
        if version is not None:
            older = tuple(m for m in db._MIGRATIONS if m.version <= version)
            patch.setattr(db, "_MIGRATIONS", older)
        await db.open_db()
        try:
            await db.run_migrations()
        finally:
            await db.close_db()


def schema_version(database: Path) -> int:
    """``PRAGMA user_version``, read without touching the file."""
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def recorded_success(database: Path) -> str | None:
    """The ``backup_last_ok_at`` a database holds, read without touching the file."""
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'backup_last_ok_at'"
        ).fetchone()
    return None if row is None else str(row[0])
