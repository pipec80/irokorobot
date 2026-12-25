"""What a restore moves aside, and how it goes back (Plan 0097 D-7).

Before anything moves, the plan is written to ``restore-in-progress.json`` beside the database,
flushed to disk and replaced in one step. The plan has two phases:

- ``moving``: each original is where it was or aside, whole, because every move is one rename;
  nothing new has been written yet;
- ``placing``: every original is aside, and its place holds nothing or what the restore wrote.

Undoing reads only that file, so it works after any cut, a cut of an earlier undo included. A move
never crosses a volume (documents kept on another drive are set aside on that drive), so no file
is ever half in two places.

The file holds no path: only which of the fixed places had something, the names of the folders
that keep it and a mark of which documents folder was meant. Every place comes from the settings
of now, so an edited file, or a data folder copied elsewhere, can never send a move or a removal
anywhere else; and a documents folder changed since the cut is refused.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
from typing import TYPE_CHECKING, Final

from server.backup.snapshot import COMMISSIONING_DIR
from server.exceptions import BackupError, BackupFailure
from server.memory.deletion_register import register_path
from server.memory.document_originals import ORIGINALS_DIR
from server.memory.document_queue_files import QUEUE_DIR
from server.restore_marker import progress_path, restore_half_way
from server.settings import settings

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "Move",
    "Plan",
    "blocked",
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

# The sidecars go with their database: one left behind would be read as the new one's. They are
# also the only items that may vanish on their own, when something closes the database.
_SIDECARS: Final = {"wal": "-wal", "shm": "-shm", "journal": "-journal"}
_DOCUMENT_ITEMS: Final = ("originals", "queue")
_ITEMS: Final = ("database", *_SIDECARS, "commissioning", *_DOCUMENT_ITEMS)
_KEYS: Final = frozenset(
    {"phase", "folder", "documents_folder", "documents_mark", "existed", "new_register"}
)
#: The only name a folder that keeps what was in place can have.
_ASIDE_NAME: Final = re.compile(r"before-restore-\d{8}-\d{6}(-\d{1,4})?")


class _Phase(StrEnum):
    MOVING = "moving"
    PLACING = "placing"


@dataclass(frozen=True)
class Move:
    """One thing the restore replaces.

    Attributes:
        item: Which of the fixed things it is.
        place: Where the server keeps it.
        aside: Where what was there goes; ``None`` for the register, which only a restore with no
            register here writes.
        existed: Whether there was something at ``place`` when the restore began.
    """

    item: str
    place: Path
    aside: Path | None
    existed: bool


def _places() -> dict[str, Path]:
    """Where the current settings keep each thing a restore replaces."""
    database = settings.brain_db_path.resolve()
    documents = settings.documents_dir.resolve()
    return {
        "database": database,
        **{item: database.with_name(database.name + suffix) for item, suffix in _SIDECARS.items()},
        "commissioning": database.parent / COMMISSIONING_DIR,
        "originals": documents / ORIGINALS_DIR,
        "queue": documents / QUEUE_DIR,
    }


def _documents_mark() -> str:
    """Which documents folder the settings mean: the same for a data folder copied with it inside."""
    data = settings.brain_db_path.resolve().parent
    documents = settings.documents_dir.resolve()
    meant = documents.relative_to(data) if documents.is_relative_to(data) else documents
    return hashlib.sha256(meant.as_posix().encode()).hexdigest()


@dataclass(frozen=True)
class Plan:
    """What one restore moves; all the progress file holds besides the phase.

    Attributes:
        folder: The name of the folder in the data folder's ``backups`` that keeps what was there.
        documents_folder: The name of a second one inside the documents folder, when that is on
            another volume.
        documents_mark: Which documents folder was in use, without its path.
        existed: The items that had something in place when the restore began.
        new_register: Whether there was no register here and the restore writes the backup's.
    """

    folder: str
    documents_folder: str | None
    documents_mark: str
    existed: frozenset[str]
    new_register: bool

    def folders(self) -> tuple[Path, ...]:
        """The folders that keep what was in place."""
        aside = settings.brain_db_path.resolve().parent / "backups" / self.folder
        if self.documents_folder is None:
            return (aside,)
        return (aside, settings.documents_dir.resolve() / self.documents_folder)

    def moves(self) -> list[Move]:
        """Every move, the database first."""
        folders = self.folders()
        aside = folders[0]
        documents_aside = aside / "documents" if self.documents_folder is None else folders[1]
        moves = [
            Move(
                item,
                place,
                (documents_aside if item in _DOCUMENT_ITEMS else aside) / place.name,
                item in self.existed,
            )
            for item, place in _places().items()
        ]
        if self.new_register:
            moves.append(Move("register", register_path().resolve(), None, existed=False))
        return moves


def pending() -> bool:
    """Whether a restore was left half way."""
    return restore_half_way()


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


def plan_moves(name: str, *, new_register: bool) -> Plan:
    """Say what goes where, without touching anything.

    Args:
        name: The name wanted for the folder that keeps what was in place.
        new_register: Whether there is no register here and the restore writes the backup's.

    Returns:
        The plan.
    """
    data = settings.brain_db_path.resolve().parent
    documents = settings.documents_dir.resolve()
    folder = _unused(data / "backups" / name).name
    documents_folder = None
    if not _same_volume(data, documents):
        documents_folder = _unused(documents / name).name
    existed = frozenset(item for item, place in _places().items() if present(place))
    return Plan(folder, documents_folder, _documents_mark(), existed, new_register)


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


def _write(phase: _Phase, plan: Plan) -> None:
    """Replace the progress file in one step, and only once the new one is on disk."""
    content = {
        "phase": phase.value,
        "folder": plan.folder,
        "documents_folder": plan.documents_folder,
        "documents_mark": plan.documents_mark,
        "existed": sorted(plan.existed),
        "new_register": plan.new_register,
    }
    progress = progress_path()
    temporary = progress.with_name(progress.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(content, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(progress)
    _sync_folder(progress.parent)


def _aside_name(value: object) -> str:
    if not isinstance(value, str) or not _ASIDE_NAME.fullmatch(value):
        raise ValueError("not the name of a folder of a restore")
    return value


def _read() -> tuple[_Phase, Plan]:
    """What the progress file says, checked whole before anything is touched.

    Raises:
        BackupError: ``restore_stuck`` when it cannot be read or holds anything this module would
            not write: nothing is touched on a guess.
    """
    try:
        content = json.loads(progress_path().read_text(encoding="utf-8"))
        if set(content) != _KEYS:
            raise ValueError("other keys")
        existed, new_register = content["existed"], content["new_register"]
        if not (
            isinstance(existed, list)
            and len(set(existed)) == len(existed)
            and set(existed) <= set(_ITEMS)
            and isinstance(new_register, bool)
            and content["documents_mark"] == _documents_mark()  # never another documents folder
        ):
            raise ValueError("other values")
        documents_folder = content["documents_folder"]
        plan = Plan(
            _aside_name(content["folder"]),
            None if documents_folder is None else _aside_name(documents_folder),
            content["documents_mark"],
            frozenset(existed),
            new_register,
        )
        return _Phase(content["phase"]), plan
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        logger.error("The progress of a restore cannot be read (%s)", type(exc).__name__)
        raise BackupError(BackupFailure.RESTORE_STUCK) from None


def _cannot_go_back(phase: _Phase, move: Move) -> bool:
    """Whether what was found for one item leaves no safe way to put its original back."""
    if not move.existed or move.aside is None:
        return False
    aside, here = present(move.aside), present(move.place)
    if phase is _Phase.PLACING:
        # Never remove what is in a place unless its original is where it was set aside.
        return not aside
    if aside:
        return here  # something else occupies the place
    return not here and move.item not in _SIDECARS  # the original is nowhere


def _require_undoable(phase: _Phase, plan: Plan) -> None:
    """Refuse before the first change what could only be undone half way.

    Raises:
        BackupError: ``restore_stuck``.
    """
    if any(_cannot_go_back(phase, move) for move in plan.moves()):
        logger.error("A restore left half way cannot be undone without help")
        raise BackupError(BackupFailure.RESTORE_STUCK)


def blocked() -> bool:
    """Whether a restore was left half way that running it again will not finish.

    It only looks.
    """
    if not pending():
        return False
    try:
        _require_undoable(*_read())
    except BackupError:
        return True
    return False


def move_aside(plan: Plan) -> None:
    """Write the plan on disk, then set aside everything that is in place.

    Args:
        plan: From :func:`plan_moves`.

    Raises:
        OSError: If a move is refused (Windows refuses a file another program holds open);
            :func:`undo` puts back what had moved.
    """
    _write(_Phase.MOVING, plan)
    moved: set[Path] = set()
    for move in plan.moves():
        if move.aside is None or not move.existed:
            continue
        move.aside.parent.mkdir(parents=True, exist_ok=True)
        _rename(move.place, move.aside)
        moved.update((move.place.parent, move.aside.parent))
    for folder in moved:
        _sync_folder(folder)
    _write(_Phase.PLACING, plan)


def _drop_empty(plan: Plan) -> None:
    """Remove the folders made to keep things aside that keep nothing."""
    made = {move.aside.parent for move in plan.moves() if move.aside is not None}
    made |= set(plan.folders())
    for folder in sorted(made, key=lambda path: len(path.parts), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def _forget_progress() -> None:
    progress = progress_path()
    progress.with_name(progress.name + ".tmp").unlink(missing_ok=True)
    progress.unlink(missing_ok=True)
    _sync_folder(progress.parent)


def undo() -> None:
    """Put back what the progress file says; it can be called again after any cut.

    Raises:
        BackupError: ``restore_stuck`` when the file cannot be trusted, or an original is not
            where it can be put back from; nothing is touched then.
        OSError: If something cannot be removed or moved; the progress file stays.
    """
    phase, plan = _read()
    _require_undoable(phase, plan)
    if phase is _Phase.PLACING:
        for move in plan.moves():
            _remove(move.place)
        _write(_Phase.MOVING, plan)
    for move in plan.moves():
        if move.aside is None or not move.existed or not present(move.aside):
            continue
        _rename(move.aside, move.place)
        _sync_folder(move.place.parent)
    _drop_empty(plan)
    _forget_progress()


def _sync_written(plan: Plan) -> None:
    """Make durable every name the restore wrote: each folder it filled and the ones above."""
    folders = [settings.brain_db_path.resolve().parent, settings.documents_dir.resolve()]
    for move in plan.moves():
        if move.place.is_dir():
            folders.append(move.place)
            folders.extend(path for path in move.place.rglob("*") if path.is_dir())
    for folder in folders:
        _sync_folder(folder)


def commit() -> tuple[Path, ...]:
    """Close a restore that succeeded: the plan goes, and what was in place stays aside.

    Returns:
        The folders that keep what was in place; empty when nothing was there.
    """
    _phase, plan = _read()
    _sync_written(plan)
    _drop_empty(plan)
    _forget_progress()
    return tuple(folder for folder in plan.folders() if folder.is_dir())
