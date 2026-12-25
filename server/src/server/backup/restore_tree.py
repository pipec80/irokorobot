"""What came back from restic, checked before anything of this machine moves (Plan 0097).

A typed snapshot id is restored whoever made it, and a backup may come from another machine,
drive letter or operating system. So nothing is assumed about the paths below the fetched folder:
the one ``manifest.json`` says where the staged copy is, and the documents are the saved folders
that are not on the way to anything else.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Final

import sqlite_vec

from server import db
from server.backup.snapshot import DATABASE_FILENAME, MANIFEST_FILENAME
from server.exceptions import BackupError, BackupFailure, BrainMemoryError
from server.memory.deletion_register import REGISTER_FILENAME, last_seq
from server.memory.document_originals import ORIGINALS_DIR
from server.memory.document_queue_files import QUEUE_DIR

__all__ = ["FetchedSnapshot", "read_fetched"]

logger = logging.getLogger(__name__)

# A manifest is three short values; anything longer is not one of ours.
_MANIFEST_MAX_BYTES: Final = 4_096
# No backup of ours is older than the robot; the upper bound keeps every zone inside the calendar.
_YEARS: Final = range(2000, 9999)


@dataclass(frozen=True)
class FetchedSnapshot:
    """A restored snapshot that passed every check.

    Attributes:
        root: Holds ``omnibot.db``, ``deletions.jsonl`` and ``commissioning/``.
        originals: The kept originals, or ``None`` when the snapshot has none.
        queue: The queued documents, or ``None``.
        taken_at: When the backup was made (aware).
        schema_version: The schema of its database.
    """

    root: Path
    originals: Path | None
    queue: Path | None
    taken_at: datetime
    schema_version: int


def _refused(why: str, reason: BackupFailure = BackupFailure.FAILED) -> BackupError:
    """The refusal to raise; ``why`` is a closed phrase for the log, never a path."""
    logger.warning("The fetched snapshot is refused: %s", why)
    return BackupError(reason)


def _walk(folder: Path) -> tuple[list[Path], list[Path]]:
    """Every file and every folder below ``folder``.

    A link or a junction refuses the whole snapshot: a copy through one could bring in what is
    outside it, and no backup of ours holds one.
    """
    files: list[Path] = []
    folders: list[Path] = []
    waiting = [folder]
    while waiting:
        with os.scandir(waiting.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    raise _refused("it holds a link")
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
                    waiting.append(Path(entry.path))
                else:
                    files.append(Path(entry.path))
    return files, folders


def _manifest(path: Path) -> tuple[int, datetime, int]:
    """The schema version, the instant and the register's last line that the manifest says."""
    if path.stat().st_size > _MANIFEST_MAX_BYTES:
        raise _refused("its manifest is too large")
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        schema, seq = content["schema_version"], content["register_seq"]
        taken_at = datetime.fromisoformat(content["taken_at"])
    except (ValueError, KeyError, TypeError, RecursionError):
        raise _refused("its manifest cannot be read") from None
    if not (type(schema) is int and schema > 0 and type(seq) is int and seq >= 0):  # no bool
        raise _refused("its manifest holds another kind of value")
    if taken_at.tzinfo is None:
        raise _refused("its manifest has a time with no zone")
    if taken_at.year not in _YEARS:
        raise _refused("its manifest has a time outside any backup")
    return schema, taken_at, seq


def _check_database(database: Path, schema_version: int) -> None:
    """The copy opens, passes SQLite's integrity check and is at the manifest's schema."""
    if not database.is_file():
        raise _refused("it has no database")
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as copy:
            copy.enable_load_extension(True)
            copy.load_extension(sqlite_vec.loadable_path())
            copy.enable_load_extension(False)
            healthy = copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            version = int(copy.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        raise _refused(type(exc).__name__, BackupFailure.UNHEALTHY) from None
    if not healthy:
        raise _refused("its database fails the integrity check", BackupFailure.UNHEALTHY)
    if version != schema_version:
        raise _refused("its database and its manifest disagree")


def _documents(root: Path, folders: list[Path]) -> tuple[Path | None, Path | None]:
    """The saved ``originals`` and ``queue``, wherever the other machine kept them.

    A folder of the same name on the way to the staged copy or to another one is only part of a
    path.
    """
    named = [
        folder
        for folder in folders
        if folder.name in (ORIGINALS_DIR, QUEUE_DIR) and not folder.is_relative_to(root)
    ]
    on_the_way = {parent for folder in (*named, root) for parent in folder.parents}
    saved = [folder for folder in named if folder not in on_the_way]
    by_name = {folder.name: folder for folder in saved}
    if len(by_name) != len(saved) or len({folder.parent for folder in saved}) > 1:
        raise _refused("its documents are in more than one place")
    return by_name.get(ORIGINALS_DIR), by_name.get(QUEUE_DIR)


def read_fetched(folder: Path) -> FetchedSnapshot:
    """Check what restic restored into ``folder``; blocking, and it changes nothing.

    Args:
        folder: The folder restored into, absolute.

    Returns:
        Where each part of the snapshot is.

    Raises:
        BackupError: ``schema_too_new`` for a database from a newer server, ``unhealthy`` for one
            that fails its check, ``failed`` for anything that is not a snapshot of ours.
        OSError: If the folder cannot be read.
    """
    files, folders = _walk(folder)
    manifests = [path for path in files if path.name == MANIFEST_FILENAME]
    if len(manifests) != 1:
        raise _refused("it does not have exactly one manifest")
    root = manifests[0].parent
    schema_version, taken_at, register_seq = _manifest(manifests[0])
    if schema_version > db.latest_schema_version():
        raise _refused("it is from a newer server", BackupFailure.SCHEMA_TOO_NEW)
    _check_database(root / DATABASE_FILENAME, schema_version)
    try:
        saved_seq = last_seq(root / REGISTER_FILENAME)
    except BrainMemoryError:
        raise _refused("its register cannot be read") from None
    if saved_seq != register_seq:
        raise _refused("its register and its manifest disagree")
    originals, queue = _documents(root, folders)
    wanted = [path for path in (root, originals, queue) if path is not None]
    if any(not any(path.is_relative_to(part) for part in wanted) for path in files):
        raise _refused("it holds files that would be left out")
    return FetchedSnapshot(root, originals, queue, taken_at, schema_version)
