"""What a restore moves aside, and how it goes back (Plan 0097 D-7).

Before anything moves, the whole list is written to ``restore-in-progress.json`` beside the
database, flushed to disk and replaced in one step. The list has two phases:

- ``moving``: each original is where it was or aside, whole, because every move is one rename;
  nothing new has been written yet;
- ``placing``: every original is aside, and its place holds nothing or what the restore wrote.

Undoing reads only that file, so it works after any cut, a cut of an earlier undo included. A move
never crosses a volume (documents kept on another drive are set aside on that drive), so no file
is ever half in two places.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
import json
import logging
import os
import shutil
import sqlite3
from typing import TYPE_CHECKING, Final

from server.exceptions import BackupError, BackupFailure
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = [
    "Move",
    "commit",
    "move_aside",
    "pending",
    "plan_moves",
    "present",
    "progress_path",
    "require_free",
    "undo",
]

logger = logging.getLogger(__name__)

PROGRESS_FILENAME: Final = "restore-in-progress.json"


class _Phase(StrEnum):
    MOVING = "moving"
    PLACING = "placing"


@dataclass(frozen=True)
class Move:
    """One thing the restore replaces.

    Attributes:
        place: Where the server keeps it.
        aside: Where what was there goes; ``None`` when nothing was there and the undo only
            removes what the restore wrote.
        existed: Whether there was something at ``place`` when the restore began.
    """

    place: Path
    aside: Path | None
    existed: bool


def progress_path() -> Path:
    """The file that lists a restore that is under way, beside the database."""
    return settings.brain_db_path.resolve().parent / PROGRESS_FILENAME


def pending() -> bool:
    """Whether a restore was left half way."""
    return progress_path().exists()


def present(path: Path) -> bool:
    """Whether there is anything at ``path``, a link that leads nowhere included."""
    return path.is_symlink() or path.is_junction() or path.exists()


def require_free(database: Path) -> None:
    """Refuse while another connection has the live database open.

    A silent port is not enough: on Linux a rename moves a file that a process holds, which would
    go on writing to the old one. In exclusive locking mode the first use of a WAL database takes
    the file's exclusive lock, and any other open connection prevents it. Nothing stays held, so
    the moves that follow are not blocked. A database that is missing or damaged keeps nobody
    out: that is when a restore is needed most.

    Args:
        database: The live database, absolute.

    Raises:
        BackupError: ``database_in_use``.
    """
    if not database.is_file():
        return
    log_was_there = database.with_name(database.name + "-wal").exists()
    try:
        with closing(
            sqlite3.connect(
                f"{database.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None
            )
        ) as live:
            # A log that a killed process left stays as it is: folding it in would change files
            # that a restore which fails afterwards has to give back byte for byte.
            live.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, log_was_there)
            live.execute("PRAGMA locking_mode = EXCLUSIVE")
            live.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorname", "").startswith("SQLITE_BUSY"):
            raise BackupError(BackupFailure.DATABASE_IN_USE) from None
        logger.info("The live database could not be tried (%s)", type(exc).__name__)


def _same_volume(first: Path, second: Path) -> bool:
    """Whether a rename can go from one folder to the other; neither has to exist yet."""
    devices = [
        next(folder for folder in (path, *path.parents) if folder.exists()).stat().st_dev
        for path in (first, second)
    ]
    return devices[0] == devices[1]


def _unused(folder: Path) -> Path:
    """``folder``, or the first numbered name beside it that nothing has."""
    candidate, number = folder, 1
    while present(candidate):
        number += 1
        candidate = folder.with_name(f"{folder.name}-{number}")
    return candidate


def plan_moves(
    name: str, *, database: Path, documents: Path, places: Sequence[str], new: Sequence[Path]
) -> tuple[list[Move], tuple[Path, ...]]:
    """Say what goes where, without touching anything.

    Args:
        name: The name of the folder that keeps what was in place.
        database: The live database, absolute; its folder is the data folder.
        documents: The documents folder, absolute.
        places: The folders of ``documents`` that the restore replaces.
        new: Files that do not exist and that the restore writes.

    Returns:
        The moves, and the folders that keep what was in place: one in the data folder's
        ``backups``, and a second one inside ``documents`` when they are on another volume.
    """
    data = database.parent
    aside = _unused(data / "backups" / name)
    documents_aside = aside / "documents"
    folders: tuple[Path, ...] = (aside,)
    if not _same_volume(data, documents):
        documents_aside = _unused(documents / name)
        folders = (aside, documents_aside)
    # The sidecars go with their database: one left behind would be read as the new one's.
    sidecars = (
        database.with_name(database.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")
    )
    pairs = [(path, aside / path.name) for path in (*sidecars, data / "commissioning")]
    pairs += [(documents / folder, documents_aside / folder) for folder in places]
    moves = [Move(place, target, present(place)) for place, target in pairs]
    moves += [Move(path, None, existed=False) for path in new]
    return moves, folders


def _sync_folder(folder: Path) -> None:
    """Make the renames inside ``folder`` durable; Windows cannot open a folder to sync it."""
    if os.name == "nt" or not folder.is_dir():
        return
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _rename(source: Path, target: Path) -> None:
    source.rename(target)


def _remove(path: Path) -> None:
    """Remove what is at ``path``; a link goes as a link, never what it leads to."""
    if path.is_junction():
        path.rmdir()
    elif path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _write(phase: _Phase, moves: Sequence[Move], folders: Sequence[Path]) -> None:
    """Replace the progress file in one step, and only once the new one is on disk."""
    listed = [
        {
            "place": str(move.place),
            "aside": None if move.aside is None else str(move.aside),
            "existed": move.existed,
        }
        for move in moves
    ]
    progress = progress_path()
    temporary = progress.with_name(progress.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(
            {"phase": phase.value, "moves": listed, "folders": [str(f) for f in folders]}, handle
        )
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(progress)
    _sync_folder(progress.parent)


def _read() -> tuple[_Phase, list[Move], tuple[Path, ...]]:
    """What the progress file lists.

    Raises:
        BackupError: ``failed`` when it cannot be read: nothing is touched on a guess.
    """
    path_type = type(progress_path())
    try:
        content = json.loads(progress_path().read_text(encoding="utf-8"))
        moves = [
            Move(
                path_type(item["place"]),
                None if item["aside"] is None else path_type(item["aside"]),
                bool(item["existed"]),
            )
            for item in content["moves"]
        ]
        return _Phase(content["phase"]), moves, tuple(map(path_type, content["folders"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.error("The progress of a restore cannot be read (%s)", type(exc).__name__)
        raise BackupError(BackupFailure.FAILED) from None


def move_aside(moves: Sequence[Move], folders: Sequence[Path]) -> None:
    """List the restore on disk, then set aside everything that is in place.

    Args:
        moves: What goes where, from :func:`plan_moves`.
        folders: The folders that keep what was in place.

    Raises:
        OSError: If a move is refused (Windows refuses a file another program holds open);
            :func:`undo` puts back what had moved.
    """
    _write(_Phase.MOVING, moves, folders)
    moved: set[Path] = set()
    for move in moves:
        if move.aside is None or not move.existed:
            continue
        move.aside.parent.mkdir(parents=True, exist_ok=True)
        _rename(move.place, move.aside)
        moved.update((move.place.parent, move.aside.parent))
    for folder in moved:
        _sync_folder(folder)
    _write(_Phase.PLACING, moves, folders)


def _drop_empty(moves: Sequence[Move], folders: Sequence[Path]) -> None:
    """Remove the folders made to keep things aside that keep nothing."""
    made = {move.aside.parent for move in moves if move.aside is not None} | set(folders)
    for folder in sorted(made, key=lambda path: len(path.parts), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _forget_progress() -> None:
    progress = progress_path()
    progress.with_name(progress.name + ".tmp").unlink(missing_ok=True)
    progress.unlink(missing_ok=True)
    _sync_folder(progress.parent)


def undo() -> None:
    """Put back what the progress file lists; it can be called again after any cut.

    Raises:
        BackupError: ``failed`` when the file cannot be read, or a place would be removed or
            overwritten without its original being safely aside.
        OSError: If something cannot be removed or moved; the progress file stays.
    """
    phase, moves, folders = _read()
    if phase is _Phase.PLACING:
        # Never remove what is in a place unless its original is where it was set aside.
        if any(m.existed and m.aside is not None and not present(m.aside) for m in moves):
            raise BackupError(BackupFailure.FAILED)
        for move in moves:
            _remove(move.place)
        _write(_Phase.MOVING, moves, folders)
    for move in moves:
        if move.aside is None or not present(move.aside):
            continue
        if present(move.place):
            raise BackupError(BackupFailure.FAILED)
        _rename(move.aside, move.place)
        _sync_folder(move.place.parent)
    _drop_empty(moves, folders)
    _forget_progress()


def commit() -> tuple[Path, ...]:
    """Close a restore that succeeded: the list goes, and what was in place stays aside.

    Returns:
        The folders that keep what was in place; empty when nothing was there.
    """
    _phase, moves, folders = _read()
    _drop_empty(moves, folders)
    _forget_progress()
    return tuple(folder for folder in folders if folder.is_dir())
