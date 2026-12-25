"""What one backup holds, staged in a folder before restic reads it (Plan 0097 D-2, D-3).

A copy of the database with no face and no voice, then the deletion register (after the database,
so it is never behind it), the commissioning folder and a manifest. The kept originals and the
queue are not copied: restic reads them where they are.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import logging
import shutil
import sqlite3
from typing import TYPE_CHECKING, Final

import sqlite_vec

from server import db
from server.backup.workers import finish_despite_cancel, in_thread, remove_or_report
from server.exceptions import BackupError, BackupFailure, BrainMemoryError
from server.memory.db_health import is_damaged
from server.memory.deletion_register import REGISTER_FILENAME, last_seq, register_path
from server.memory.document_originals import ORIGINALS_DIR
from server.memory.document_queue_files import QUEUE_DIR
from server.settings import settings
from server.timestamps import instant_text

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

__all__ = [
    "COMMISSIONING_DIR",
    "DATABASE_FILENAME",
    "MANIFEST_FILENAME",
    "StagedSnapshot",
    "restoring_folder",
    "stage_snapshot",
    "staging_folder",
]

logger = logging.getLogger(__name__)

DATABASE_FILENAME: Final = "omnibot.db"
MANIFEST_FILENAME: Final = "manifest.json"
#: The folder of the alta's record, beside the database.
COMMISSIONING_DIR: Final = "commissioning"
# Everything that is a face or a voice; the vectors of text stay.
_BIOMETRIC_TABLES: Final = ("vec_faces", "face_profiles", "voice_profiles")


@dataclass(frozen=True)
class StagedSnapshot:
    """A backup ready for restic.

    Attributes:
        root: Holds ``omnibot.db``, ``deletions.jsonl``, ``manifest.json`` and
            ``commissioning/`` (the register and the folder only when they exist).
        paths: What to save: ``root``, then ``originals/`` and ``queue/`` when they exist.
    """

    root: Path
    paths: tuple[Path, ...]


def staging_folder() -> Path:
    """Where every backup is staged: the same folder, so restic finds its previous snapshot."""
    return settings.brain_db_path.parent / "backups" / "staging" / "snapshot"


def restoring_folder() -> Path:
    """Where a snapshot is fetched to: household data in the clear while it is there."""
    return settings.brain_db_path.resolve().parent / "backups" / "restoring"


def _emptied(folder: Path) -> Path:
    """Make ``folder`` empty, whatever a cut left in it, and return it resolved."""
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    return folder.resolve()


def _strip_biometrics(database: Path) -> int:
    """Erase every face and voice from the copy, down to the bytes, and check it; blocking.

    A database of an older schema (copied before a migration) may lack one of the tables.

    Returns:
        The copy's own schema version.

    Raises:
        BackupError: If the copy stays in WAL mode or is damaged.
        sqlite3.Error: If SQLite cannot complete a step.
    """
    with closing(sqlite3.connect(database, isolation_level=None)) as copy:
        copy.enable_load_extension(True)
        copy.load_extension(sqlite_vec.loadable_path())
        copy.enable_load_extension(False)
        # Out of WAL mode first: in it, the main file kept a deleted vector's bytes (D-3).
        if copy.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
            raise BackupError(BackupFailure.FAILED)
        copy.execute("PRAGMA secure_delete = ON")
        found = {row[0] for row in copy.execute("SELECT name FROM sqlite_master")}
        for table in _BIOMETRIC_TABLES:
            if table in found:
                copy.execute(f"DELETE FROM {table}")  # noqa: S608 - a fixed name
        copy.execute("VACUUM")
        if is_damaged(copy):  # a restore would refuse it
            raise BackupError(BackupFailure.UNHEALTHY)
        return int(copy.execute("PRAGMA user_version").fetchone()[0])


async def _copy_database(target: Path) -> int:
    """Copy the live database to ``target``, strip it and return its schema version."""
    with closing(sqlite3.connect(target, check_same_thread=False)) as copy:
        await finish_despite_cancel(db.copy_into(copy))
    return await in_thread(_strip_biometrics, target)


def _add_the_files(root: Path, schema_version: int, now: datetime) -> None:
    """Copy the register and the commissioning folder, and write the manifest; blocking."""
    register = register_path()
    if register.is_file():
        shutil.copyfile(register, root / REGISTER_FILENAME)
    commissioning = settings.brain_db_path.parent / COMMISSIONING_DIR
    if commissioning.is_dir():
        shutil.copytree(commissioning, root / COMMISSIONING_DIR, copy_function=shutil.copyfile)
    manifest = {
        "schema_version": schema_version,
        "taken_at": instant_text(now),
        "register_seq": last_seq(root / REGISTER_FILENAME),
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")


def _document_folders() -> tuple[Path, ...]:
    """The documents restic reads in place; the inbox holds the owner's own copies and stays out."""
    folders = (settings.documents_dir / name for name in (ORIGINALS_DIR, QUEUE_DIR))
    return tuple(folder.resolve() for folder in folders if folder.is_dir())


async def stage_snapshot(staging: Path, *, now: datetime) -> StagedSnapshot:
    """Stage one backup of the open database and the files beside it.

    Args:
        staging: The folder to fill; whatever it holds is removed first. The callers use
            :func:`staging_folder`.
        now: The instant written in the manifest (timezone-aware).

    Returns:
        The staged snapshot.

    Raises:
        BackupError: ``unhealthy`` for a copy that fails its check or an unreadable register,
            ``failed`` for a disk or database error; ``staging`` is removed then.
        BrainMemoryError: If the database is not open.
        asyncio.CancelledError: After the running step ended and ``staging`` was removed.
    """
    complete = False
    try:
        root = await in_thread(_emptied, staging)
        schema_version = await _copy_database(root / DATABASE_FILENAME)
        try:
            await in_thread(_add_the_files, root, schema_version, now)
        except BrainMemoryError as exc:  # the register's copy cannot be read
            raise BackupError(BackupFailure.UNHEALTHY) from exc
        paths = (root, *_document_folders())
        complete = True
    except (OSError, sqlite3.Error) as exc:
        # The class only, and `from None`: the message of either may name a path.
        logger.warning("Snapshot not staged (%s)", type(exc).__name__)
        raise BackupError(BackupFailure.FAILED) from None
    finally:
        if not complete:
            # A copy made half way may still hold the faces and the voices.
            await remove_or_report(staging)
    return StagedSnapshot(root=root, paths=paths)
