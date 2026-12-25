"""The inbox of the document loading queue: a dropped file becomes a queued job (Plan 0093 Task 2).

The owner copies files into ``DOCUMENTS_DIR/inbox/normal/`` or ``inbox/sensitive/`` (the folder
suggests the level; the owner's review confirms it). ``intake_once`` is one tick of the intake: while
nobody is talking to the robot it takes **at most one** file, the oldest one that is stable and can
be taken, and turns it into a ``queued`` job whose file waits in ``queue/<job_id>/``.

The rule that shapes everything below: the intake never deletes the owner's only copy because of its
own doubt or its own bug. When it cannot go on with a file for a reason that is not the file's
fault (another process holds it, a read error, a database error, an unexpected error of the gate,
a failure to place it, a size that grew, a swap), the file goes back to the inbox path it came
from, is skipped for a few ticks, and one closed line is logged. The give-back first checks the
folders are still real folders; if they are not, or something already has that name, the file stays
staged, is retried, logged once and counted (``IgnoredInInbox.stuck``). Only a file the gate refuses
once its rule is known (not what it says, an unsafe Office file; D-22) is deleted, after its
refused job row is written, and an entry that is not a plain file (a link or junction put in its
place) is removed as an entry.

What is looked at, and what is left alone. A file is a candidate only when its size and modification
time are the same on two ticks. Names starting with ``~$`` (an Office lock) or ``.`` are never taken,
and neither is anything that is not a plain file (``document_inbox_files``: a link, a junction, a
hard link, a folder; a subfolder of the inbox is never read). A file whose extension has no format
rule, or that is over its rule's size cap, is not ours to delete or to read: it stays in the inbox
untouched (never renamed, opened or hashed), one closed line is logged for it per process and
``ignored_in_inbox`` counts it by reason. Each tick first checks that ``DOCUMENTS_DIR`` itself and
its fixed subfolders are real folders (an ``lstat`` each); if one is a link or a junction the tick
does nothing and logs one closed warning. The ancestors of ``DOCUMENTS_DIR`` are the owner's
configuration and out of scope: they are trusted.

The order of one intake, and why. The job id is the name of the file's folder, but the job needs the
file's hash, and hashing must happen *after* the file left the inbox (a malicious process could swap
it between a hash and a rename). So: (1) the folders are checked again and the file is renamed to
``queue/.staging-<token><suffix>``; (2) there it is looked at again (``lstat``: still a plain file,
and the same ``(st_dev, st_ino)`` the scan saw, else it is put back and logged ``swapped``), held
against writers and deleters (on Windows a writer that allows rename can still hold it), its size is
read again, and it is checked by the gate and hashed, all off the event loop; (3) the job is
inserted; (4) the hold is closed and the staged file moves into ``queue/<job_id>/`` under a fixed
name. A file another process still holds waits staged and is retried for a few ticks, then goes back
to the inbox. A crash anywhere leaves at most a ``.staging-*`` entry, whose file the next tick gives back
to the owner in ``inbox/sensitive/`` (the safer level) as ``recuperado-<token><suffix>`` (an entry
that is not a plain file is removed as an entry), or a queued job whose folder is missing. When the
recovered file is hashed it matches that live job, and a ``queued`` job with no original in its
folder (missing or empty) adopts it: the file becomes that job's original (outcome ``adopted``),
no new row, nothing deleted (only when the bytes are not refused, and its folder is a real one). Only
a live duplicate whose original is present is refused. Before the staged file moves into
``queue/<job_id>/`` that folder is looked at: if a link, a junction or a file has its name, the file
goes back (``folder_not_plain``) and nothing is written through it; a new job that fails to place its
file is cancelled and the empty folder it left is removed. A file whose rename fails is
skipped for a few ticks and the next candidate is tried, so one stuck file never blocks the others.

A known limit (H-1): between a check (an ``lstat``) and the step it guards (a rename, a ``mkdir``,
a restore) there is a window of microseconds. Only someone who can write into the owner's own
folders can use it, and what they could do then they could already do without this program, so it
is documented and not closed.

Deleting is only ever done under ``queue/`` and never through a link: a staged entry is removed as
an entry and never walked, only a job's own folder is walked (``document_inbox_files``). Nothing
here logs a file name, a path or a text, and an exception is logged by its type or its errno only (an
``OSError``'s text carries the path): a tick logs its job id, lane, outcome and closed reason. The
module is over the size guideline because it is the tick and its memory; the filesystem half is in
``document_inbox_files`` and the database half (the job row, a live duplicate, a cancel) in
``document_inbox_jobs``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field, replace
from enum import StrEnum
import logging
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from server.idle_gate import idle_gate
from server.memory import document_inbox_files as files, document_inbox_jobs as jobs
from server.memory.conversation_record import has_open_record
from server.memory.document_gate import (
    UNREADABLE,
    DocumentRefusedError,
    FormatRule,
    check_file,
    lane_of,
    rule_for,
)
from server.memory.document_jobs import DUPLICATE, JobState, Lane, finish
from server.memory.owner_credentials import get_ready_owner
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from datetime import datetime
    import os
    from pathlib import Path

    from server.memory.document_store import DocumentLevel

logger = logging.getLogger(__name__)

__all__ = ["STAGING_PREFIX", "IgnoredInInbox", "ignored_in_inbox", "intake_once"]

_EVENT: Final = "document.intake"
_INBOX_DIR: Final = "inbox"
_QUEUE_DIR: Final = "queue"
#: The inbox folders and the level each one suggests.
_LEVEL_OF_FOLDER: Final[Mapping[str, DocumentLevel]] = {
    "normal": "normal",
    "sensitive": "sensitive",
}
_IGNORED_PREFIXES: Final = ("~$", ".")
STAGING_PREFIX: Final = ".staging-"
#: The endings of a name that Win32 strips: the entry exists but nothing can look at it by name.
_UNRESOLVABLE_TAILS: Final = (".", " ")
#: The name of a queued file (plus its lower-cased suffix): never the owner's own name.
_QUEUED_NAME: Final = "original"
#: Ticks a file whose rename failed is left alone before it is tried again.
_SKIP_TICKS: Final = 5
#: Checks of a staged file (the first at the rename) before one still held is given up.
_EXCLUSIVE_TRIES: Final = 5

# The closed reasons of the ``reason`` field that this module adds to the gate's own.
_UNSUPPORTED: Final = "unsupported"
_TOO_BIG: Final = "too_big"
_IN_USE: Final = "in_use"
_LEFTOVER: Final = "leftover"
_LEFTOVER_STUCK: Final = "leftover_stuck"
_FOLDER_NOT_PLAIN: Final = "folder_not_plain"
_CHECK_FAILED: Final = "check_failed"
_SWAPPED: Final = "swapped"
_RESTORE_BLOCKED: Final = "restore_blocked"
_LEFTOVER_RESTORED: Final = "leftover_restored"
#: The visible name a crash leftover takes in ``inbox/sensitive/`` (plus a token and its suffix).
_RECOVERED_PREFIX: Final = "recuperado-"
_SENSITIVE_DIR: Final = "sensitive"

type _Signature = tuple[int, int]
type _Identity = tuple[int, int]

# What the previous tick saw in the inbox: path -> (size, mtime_ns). A file is a candidate only when
# its entry is unchanged since then. Only the one intake loop reads and writes the four tables.
_seen: dict[Path, _Signature] = {}
# The ``(reason, path)`` pairs already logged, so one is logged once per process, not once per tick.
_logged: set[tuple[str, Path]] = set()
# Inbox path -> ticks it is still skipped after a failed rename.
_skipped: dict[Path, int] = {}
# Staged path -> (the entry it came from, checks so far) for a file another process still holds.
_pending: dict[Path, tuple[_Entry, int]] = {}
# Staged paths whose give-back is blocked (name taken, folder not plain, move failed), and the
# crash leftovers the last sweep could neither restore nor delete: both are counted for the owner.
_blocked: set[Path] = set()
_leftover_stuck: set[Path] = set()


class _Outcome(StrEnum):
    """How one intake ended, in closed terms (the ``outcome`` field of its log line)."""

    QUEUED = "queued"
    REREAD = "reread"
    ADOPTED = "adopted"
    REFUSED = "refused"
    IGNORED = "ignored"


class _NotReady(Exception):  # noqa: N818 - a signal that leaves the file for a later tick
    """The file could not leave the inbox (a folder is not plain, or the rename failed)."""

    def __init__(self, outcome: _Outcome, reason: str) -> None:
        super().__init__()
        self.outcome = outcome
        self.reason = reason


class _Held(Exception):  # noqa: N818 - a signal that keeps the staged file for a later tick
    """The file left the inbox but another process still holds it open for writing."""

    def __init__(self, staged: Path) -> None:
        super().__init__()
        self.staged = staged


class _GiveBack(Exception):  # noqa: N818 - a signal that sends the staged file back to the inbox
    """The intake cannot go on with the staged file and it is not the file's fault."""

    def __init__(
        self,
        staged: Path,
        outcome: _Outcome,
        reason: str,
        error: str | None = None,
        errno: int | None = None,
    ) -> None:
        super().__init__()
        self.staged = staged
        self.outcome = outcome
        self.reason = reason
        self.error = error
        self.errno = errno


@dataclass(frozen=True)
class IgnoredInInbox:
    """How many plain files of the inbox nothing will read, by closed reason (no names).

    Attributes:
        unsupported: Files whose extension has no format rule.
        too_big: Files over their format's size cap.
        stuck: Staged entries waiting to be given back to the inbox (a file whose name was taken,
            a folder that is not a real one, a crash leftover that could not be moved).
    """

    unsupported: int
    too_big: int
    stuck: int = 0


@dataclass(frozen=True)
class _Entry:
    """One stable-looking file of the inbox, as the scan saw it; its path is never logged."""

    path: Path = field(repr=False)
    level: DocumentLevel
    signature: _Signature
    identity: _Identity


@dataclass(frozen=True)
class _Staged:
    """A file moved into the queue folder and looked at: its rule, hash and gate answer.

    Attributes:
        path: Where it waits (a ``.staging-*`` file of the queue folder).
        rule: Its format rule.
        sha256: Its SHA-256.
        refusal: The gate's closed reason, or ``None`` when the gate passed it.
        hold: What keeps others from writing to the file; closed before the file is moved.
    """

    path: Path = field(repr=False)
    rule: FormatRule
    sha256: str
    refusal: str | None
    hold: files.Hold = field(repr=False)


@dataclass(frozen=True)
class _Step:
    """What trying one file came to: ``taken`` means the file left the inbox and ends the tick."""

    taken: bool
    job_id: int | None = None


@dataclass(frozen=True)
class _Scan:
    """What one look at the folders found; its paths are never logged."""

    folders_ok: bool
    candidates: tuple[_Entry, ...] = field(repr=False, default=())
    seen: dict[Path, _Signature] = field(repr=False, default_factory=dict)
    unsupported: tuple[Path, ...] = field(repr=False, default=())
    too_big: tuple[Path, ...] = field(repr=False, default=())
    leftovers: int = 0
    recovered: int = 0
    stuck: tuple[Path, ...] = field(repr=False, default=())


def _folders(root: Path) -> tuple[Path, ...]:
    """The fixed folders below the documents directory, parents first."""
    inbox = root / _INBOX_DIR
    return (inbox, *(inbox / name for name in _LEVEL_OF_FOLDER), root / _QUEUE_DIR)


def _prepare(root: Path) -> bool:
    """Make the fixed folders and report whether each one, ``root`` first, is a real folder.

    Each folder is checked before the next one inside it is made, so nothing is ever created
    through a link or a junction.
    """
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not files.is_plain_dir(root):
            return False
        for folder in _folders(root):
            folder.mkdir(exist_ok=True)
            if not files.is_plain_dir(folder):
                return False
    except OSError:
        return False
    return True


def _plain_folders(root: Path, directory: Path) -> bool:
    """Whether ``root``, the inbox and *directory* (a folder of the inbox) are real folders."""
    return all(files.is_plain_dir(folder) for folder in (root, root / _INBOX_DIR, directory))


def _inbox_files(root: Path) -> Iterator[tuple[DocumentLevel, Path, os.stat_result]]:
    """The plain files of the two inbox folders worth looking at: no lock, hidden or odd entry.

    Nothing is opened, renamed or hashed and no folder is made; a folder that is not a real one is
    not listed.
    """
    inbox = root / _INBOX_DIR
    for folder, level in _LEVEL_OF_FOLDER.items():
        directory = inbox / folder
        if not _plain_folders(root, directory):
            continue
        for path in directory.iterdir():
            if path.name.startswith(_IGNORED_PREFIXES):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if files.is_plain_file(info):
                yield level, path, info


def _classify(path: Path, info: os.stat_result) -> str | None:
    """Why the file is left alone (``unsupported`` or ``too_big``), or ``None`` when it may be taken.

    The name and the ``lstat`` size are all it reads: no byte of the file is touched.
    """
    try:
        rule = rule_for(path)
    except DocumentRefusedError:
        return _UNSUPPORTED
    return _TOO_BIG if info.st_size > rule.max_bytes else None


def _recover(sensitive: Path, leftover: Path) -> bool:
    """Give a crash leftover back to the owner under a visible name; ``False`` if it cannot be."""
    name = f"{_RECOVERED_PREFIX}{uuid4().hex[:8]}{files.safe_suffix(leftover.suffix)}"
    return files.is_plain_dir(sensitive) and files.restore(leftover, sensitive / name)


def _clear_leftovers(root: Path, keep: frozenset[Path]) -> tuple[int, int, tuple[Path, ...]]:
    """Sweep the ``.staging-*`` entries of a crash; a file is given back, never deleted.

    A plain file is restored to ``inbox/sensitive/`` (the safer level) as ``recuperado-<token>``
    plus its own suffix, and counted as recovered. Anything that is not a plain file (a link, a
    junction, a hard link, a folder) is removed as an entry. What cannot be done is left staged and
    reported as stuck. The files a held file waits in (*keep*) are not touched.

    Returns:
        How many entries were deleted, how many files were recovered, and the stuck ones.
    """
    queue = root / _QUEUE_DIR
    sensitive = root / _INBOX_DIR / _SENSITIVE_DIR
    deleted = recovered = 0
    stuck: list[Path] = []
    for leftover in queue.glob(f"{STAGING_PREFIX}*"):
        if leftover in keep:
            continue
        try:
            plain = files.is_plain_file(leftover.lstat())
        except FileNotFoundError:
            if leftover.name.endswith(_UNRESOLVABLE_TAILS):  # listed, so there; Win32 hides it
                stuck.append(leftover)
            continue  # otherwise it is gone already
        except OSError:  # listed but not readable: not gone, so it is reported, not skipped
            stuck.append(leftover)
            continue
        if plain:
            if _recover(sensitive, leftover):
                recovered += 1
            else:
                stuck.append(leftover)
        elif files.discard_staged(queue, leftover):
            deleted += 1
        else:
            stuck.append(leftover)
    return deleted, recovered, tuple(stuck)


def _scan(root: Path, previous: Mapping[Path, _Signature], keep: frozenset[Path]) -> _Scan:
    """Check the folders, sweep staging leftovers and list the files stable since last tick.

    Args:
        root: ``DOCUMENTS_DIR``.
        previous: What the previous tick saw.
        keep: Staged files that wait for a later tick and must not be swept as leftovers.

    Returns:
        ``folders_ok=False`` and nothing else when a fixed folder is a link or a junction (nothing
        is touched then); otherwise the stable entries oldest first, what this tick saw (to
        remember), the files left alone by reason and the leftovers deleted, recovered or stuck.
    """
    if not _prepare(root):
        return _Scan(folders_ok=False)
    deleted, recovered, stuck = _clear_leftovers(root, keep)
    seen: dict[Path, _Signature] = {}
    unsupported: list[Path] = []
    too_big: list[Path] = []
    stable: list[tuple[int, str, _Entry]] = []
    for level, path, info in _inbox_files(root):
        match _classify(path, info):
            case "unsupported":
                unsupported.append(path)
            case "too_big":
                too_big.append(path)
            case _:
                signature = (info.st_size, info.st_mtime_ns)
                seen[path] = signature
                if previous.get(path) == signature:
                    identity = (info.st_dev, info.st_ino)
                    entry = _Entry(path, level, signature, identity)
                    stable.append((info.st_mtime_ns, path.name, entry))
    stable.sort(key=lambda item: item[:2])
    return _Scan(
        folders_ok=True,
        candidates=tuple(item[2] for item in stable),
        seen=seen,
        unsupported=tuple(unsupported),
        too_big=tuple(too_big),
        leftovers=deleted,
        recovered=recovered,
        stuck=stuck,
    )


def _close(hold: files.Hold | None) -> None:
    if hold is not None:
        hold.close()


def _look(staged: Path, entry: _Entry) -> None:
    """Check the staged entry is still the plain file the scan saw (the rename could move a swap).

    Raises:
        DocumentRefusedError: If it is gone or is not a plain file (a link or junction took its
            place); no job can hold such an entry. Any other ``OSError`` is ours, not the file's.
        _GiveBack: If it is another file than the scanned one: it goes back where it came from.
    """
    try:
        info = staged.lstat()
    except FileNotFoundError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not files.is_plain_file(info):
        raise DocumentRefusedError(UNREADABLE)
    if (info.st_dev, info.st_ino) != entry.identity:
        raise _GiveBack(staged, _Outcome.REFUSED, _SWAPPED)


def _grab(staged: Path) -> files.Hold:
    """Hold the staged file against writers and deleters.

    Raises:
        _Held: If another process holds it open for writing or deleting (winerror 32 or 33).
        _GiveBack: For any other error: it goes back to the inbox and only the errno is logged.
    """
    try:
        return files.hold(staged)
    except files.FileInUseError as exc:
        raise _Held(staged) from exc
    except OSError as exc:
        raise _GiveBack(staged, _Outcome.IGNORED, _CHECK_FAILED, errno=exc.errno) from exc


def _inspect(staged: Path, hold: files.Hold) -> _Staged:
    """Read the size again, then gate and hash a staged file (no byte is read before the size).

    A read error is never a refusal: the file may be fine and our read failed.

    Raises:
        DocumentRefusedError: If the gate refuses the file once its rule is known (or it has no
            rule); only this deletes the file.
        _GiveBack: If it grew over its cap since the scan (it goes back, unhashed, to be counted)
            or any read failed (an ``OSError``, also inside the gate: only the errno is kept).
    """
    rule = rule_for(staged)
    if staged.lstat().st_size > rule.max_bytes:
        raise _GiveBack(staged, _Outcome.IGNORED, _TOO_BIG)
    refusal: str | None = None
    try:
        check_file(staged, rule)
    except DocumentRefusedError as exc:
        if isinstance(exc.__cause__, OSError):  # the gate could not read it: not a refusal
            raise _GiveBack(
                staged, _Outcome.IGNORED, _CHECK_FAILED, errno=exc.__cause__.errno
            ) from exc
        refusal = exc.reason
    return _Staged(staged, rule, files.sha256_of(staged), refusal, hold)


def _move_out(root: Path, entry: _Entry) -> Path:
    """Check the folders once more and rename the file into the queue under a staging name.

    Raises:
        _NotReady: If a folder is no longer a real folder, or the rename failed; nothing was moved.
    """
    queue = root / _QUEUE_DIR
    if not (_plain_folders(root, entry.path.parent) and files.is_plain_dir(queue)):
        raise _NotReady(_Outcome.REFUSED, _FOLDER_NOT_PLAIN)
    staged = queue / f"{STAGING_PREFIX}{uuid4().hex}{files.safe_suffix(entry.path.suffix)}"
    try:
        files.rename(entry.path, staged)
    except OSError as exc:
        raise _NotReady(_Outcome.IGNORED, _IN_USE) from exc
    return staged


def _stage(root: Path, entry: _Entry, resume: Path | None) -> _Staged:
    """Move the file into the queue folder (or resume a held one), then look at it there.

    Raises:
        _NotReady: If the file could not leave the inbox; nothing was moved or deleted.
        _Held: If another process still holds the staged file; it stays where it is.
        _GiveBack: If the staged file must go back to the inbox (a swap, a size that grew, an
            unexpected error of the checks); its hold is closed.
        DocumentRefusedError: If the staged entry cannot have a job; it has been deleted as an entry.
    """
    staged = _move_out(root, entry) if resume is None else resume
    hold: files.Hold | None = None
    try:
        _look(staged, entry)
        hold = _grab(staged)
        _look(staged, entry)
        return _inspect(staged, hold)
    except (_Held, _GiveBack):
        _close(hold)
        raise
    except DocumentRefusedError:
        _close(hold)
        files.discard_staged(root / _QUEUE_DIR, staged)
        raise
    except OSError as exc:  # a failure of ours: only the errno is logged, the file goes back
        _close(hold)
        raise _GiveBack(staged, _Outcome.IGNORED, _CHECK_FAILED, errno=exc.errno) from exc
    except Exception as exc:  # the one boundary: the type is all that is logged, the file goes back
        _close(hold)
        raise _GiveBack(staged, _Outcome.IGNORED, _CHECK_FAILED, error=type(exc).__name__) from exc


def _move_in(folder: Path, staged: Path) -> None:
    """Move a staged file into a job folder under its fixed name (the lower-cased suffix)."""
    staged.rename(folder / f"{_QUEUED_NAME}{staged.suffix}")


def _place(root: Path, staged: Path, job_id: int) -> None:
    """Move a staged file into a new ``queue/<job_id>/``: the folder must not exist yet.

    Raises:
        NotPlainFolderError: If a link, a junction or a file already has the folder's name; nothing
            is written through it.
        OSError: If the folder exists or the move failed.
    """
    folder = root / _QUEUE_DIR / str(job_id)
    files.plain_dir_or_absent(folder)
    folder.mkdir()
    _move_in(folder, staged)


def _place_adopted(root: Path, staged: Path, job_id: int) -> None:
    """Move a staged file into the folder of a job that has none (or an empty one).

    Raises:
        NotPlainFolderError: If a link, a junction or a file has the folder's name.
        OSError: If the move failed.
    """
    folder = root / _QUEUE_DIR / str(job_id)
    files.plain_dir_or_absent(folder)
    folder.mkdir(exist_ok=True)
    _move_in(folder, staged)


def _has_original(root: Path, job_id: int) -> bool:
    """Whether ``queue/<job_id>/`` holds the job's original.

    Raises:
        NotPlainFolderError: If the job's folder exists but is not a real folder.
        OSError: If the folder cannot be listed.
    """
    folder = root / _QUEUE_DIR / str(job_id)
    if not files.plain_dir_or_absent(folder):
        return False
    return any(child.name.startswith(_QUEUED_NAME) for child in folder.iterdir())


def _log(
    outcome: _Outcome,
    job_id: int | None,
    lane: Lane | None,
    reason: str | None,
    error: str | None = None,
    errno: int | None = None,
) -> None:
    """Log one intake with closed fields only (never a name, a path, a text or an error message)."""
    logger.info(
        "Document intake: %s",
        outcome.value,
        extra={
            "event": _EVENT,
            "job_id": job_id,
            "lane": None if lane is None else lane.value,
            "outcome": outcome.value,
            "reason": reason,
            "error": error,
            "errno": errno,
        },
    )


def _log_once(
    outcome: _Outcome,
    reason: str,
    path: Path,
    error: str | None = None,
    errno: int | None = None,
) -> None:
    """Log a closed line once per process for this reason and entry."""
    if (reason, path) not in _logged:
        _logged.add((reason, path))
        _log(outcome, None, None, reason, error, errno)


def _prune(reason: str, current: Iterable[Path]) -> None:
    """Forget the logged entries of *reason* that are gone, so a new file of that name logs again."""
    alive = set(current)
    _logged.difference_update({key for key in _logged if key[0] == reason and key[1] not in alive})


def _note(scan: _Scan) -> None:
    """Log what the scan left alone or cleaned, once per process for each entry."""
    for _ in range(scan.leftovers):
        _log(_Outcome.IGNORED, None, None, _LEFTOVER)
    for _ in range(scan.recovered):
        _log(_Outcome.IGNORED, None, None, _LEFTOVER_RESTORED)
    _leftover_stuck.clear()
    _leftover_stuck.update(scan.stuck)
    for reason, paths in (
        (_UNSUPPORTED, scan.unsupported),
        (_TOO_BIG, scan.too_big),
        (_LEFTOVER_STUCK, scan.stuck),
    ):
        _prune(reason, paths)
        for path in paths:
            _log_once(_Outcome.IGNORED, reason, path)
    alive = [*scan.seen, *_blocked]
    for reason in (_IN_USE, _CHECK_FAILED, _SWAPPED, _FOLDER_NOT_PLAIN, _RESTORE_BLOCKED):
        _prune(reason, alive)
    for path in [path for path in _skipped if path not in scan.seen]:
        del _skipped[path]


def _count_ignored(root: Path) -> IgnoredInInbox:
    counts = Counter(
        kind for _, path, info in _inbox_files(root) if (kind := _classify(path, info)) is not None
    )
    return IgnoredInInbox(unsupported=counts[_UNSUPPORTED], too_big=counts[_TOO_BIG])


async def ignored_in_inbox() -> IgnoredInInbox:
    """Count the files in the inbox that nothing will read, by closed reason.

    Read-only: it opens, renames and deletes nothing, makes no folder and returns no name. The
    queue's listing shows the counts so the owner knows files are waiting that nothing will read.

    Returns:
        How many plain files of ``inbox/normal/`` and ``inbox/sensitive/`` have an extension outside
        the format table, and how many are over their format's size cap (a lock file, a hidden file,
        a link and a folder are not counted), and how many staged entries wait to be given back.
    """
    counts = await asyncio.to_thread(_count_ignored, settings.documents_dir)
    return replace(counts, stuck=len(_blocked) + len(_leftover_stuck))


async def _end_refused(root: Path, job_id: int, staged: Path, lane: Lane, reason: str) -> None:
    """Finish a job as refused and delete its file (D-22): the closed reason stays in its row."""
    await finish(job_id, JobState.REFUSED, reason=reason)
    queue = root / _QUEUE_DIR
    await asyncio.to_thread(files.discard_staged, queue, staged)
    await asyncio.to_thread(files.discard_job_folder, queue, queue / str(job_id))
    _log(_Outcome.REFUSED, job_id, lane, reason)


def _place_failure(staged: Path, exc: OSError) -> _GiveBack:
    """The give-back of a file that could not go into its job folder; only the errno is kept."""
    if isinstance(exc, files.NotPlainFolderError):
        return _GiveBack(staged, _Outcome.REFUSED, _FOLDER_NOT_PLAIN)
    return _GiveBack(staged, _Outcome.IGNORED, _CHECK_FAILED, errno=exc.errno)


async def _record(owner: int, entry: _Entry, staged: _Staged, lane: Lane) -> jobs.Recorded:
    """Write the job row; the hold on the staged file is closed as soon as it is written or fails.

    The move into the job folder and a delete both need the file free.

    Raises:
        _GiveBack: If the database failed before the row: the file goes back to the inbox.
    """
    try:
        try:
            return await jobs.record(
                owner,
                file_name=files.clean_name(entry.path.name),
                level=entry.level,
                stored_format=staged.rule.stored,
                sha256=staged.sha256,
                lane=lane,
                refusal=staged.refusal,
            )
        finally:
            staged.hold.close()
    except Exception as exc:  # a failure of ours before the row: the type is all that is logged
        raise _GiveBack(
            staged.path, _Outcome.IGNORED, _CHECK_FAILED, error=type(exc).__name__
        ) from exc


async def _wants_original(root: Path, staged: Path, job_id: int) -> bool:
    """Whether the queued job *job_id* has no original yet, so the staged file can become it.

    Raises:
        _GiveBack: If its folder is not a real folder or cannot be listed: the file goes back.
    """
    try:
        return not await asyncio.to_thread(_has_original, root, job_id)
    except OSError as exc:
        raise _place_failure(staged, exc) from exc


async def _cancel_placing(root: Path, job_id: int) -> None:
    """Cancel a new job whose file could not be placed and remove the folder it left (H-4).

    The folder goes only if it is empty, or is a link, a junction or a file that took its name
    (removed as an entry): what a folder the server did not fill holds is not the server's to delete.
    """
    await jobs.cancel(job_id)
    queue = root / _QUEUE_DIR
    await asyncio.to_thread(files.discard_empty_job_folder, queue, queue / str(job_id))


async def _enqueue(owner: int, root: Path, entry: _Entry, staged: _Staged) -> int | None:
    """Make the job of a staged file: queued, queued as a re-read, adopted, or refused.

    A live duplicate whose job is ``queued`` with no original (a crash between its row and the
    move) is adopted when the bytes are not refused: the file becomes that job's original, no new
    row, nothing deleted. Any other live duplicate is refused and the file deleted.

    Raises:
        _GiveBack: If the database failed before the row, or the file could not be placed (a new job
            is then cancelled): the file goes back to the inbox, never deleted.
    """
    lane = lane_of(staged.rule)
    recorded = await _record(owner, entry, staged, lane)
    job_id = recorded.job_id
    adopting = False
    if recorded.twin is not None and await _wants_original(root, staged.path, recorded.twin):
        job_id, adopting = recorded.twin, True
    if job_id is None:
        await asyncio.to_thread(files.discard_staged, root / _QUEUE_DIR, staged.path)
        _log(_Outcome.REFUSED, None, lane, DUPLICATE)
        return None
    if recorded.refusal is not None:
        await _end_refused(root, job_id, staged.path, lane, recorded.refusal)
        return job_id
    try:
        await asyncio.to_thread(_place_adopted if adopting else _place, root, staged.path, job_id)
    except OSError as exc:
        if not adopting:  # an adopted job keeps its row and waits for the next try
            await _cancel_placing(root, job_id)
        raise _place_failure(staged.path, exc) from exc
    outcome = (
        _Outcome.ADOPTED if adopting else _Outcome.REREAD if recorded.reread else _Outcome.QUEUED
    )
    _log(outcome, job_id, lane, None)
    return job_id


def _try_restore(root: Path, entry: _Entry, back: _GiveBack) -> str | None:
    """Put the staged file back at its inbox path; ``None`` when done, else why it was not.

    The folders are checked again first, because the give-back happens late in a tick and a folder
    could have been swapped for a junction meanwhile. The one exception is a ``swapped`` file: it
    came out of whatever the name resolved to at the rename, and the only way to undo that is to
    put it back at the same name.
    """
    if back.reason != _SWAPPED and not _plain_folders(root, entry.path.parent):
        return _FOLDER_NOT_PLAIN
    return None if files.restore(back.staged, entry.path) else _RESTORE_BLOCKED


async def _give_back(root: Path, entry: _Entry, back: _GiveBack, tries: int) -> _Step:
    """Put the staged file back at its inbox path and skip it; keep it staged if that is blocked.

    Nothing is ever deleted here: the staged file may be the owner's only copy. A file kept staged
    is retried every tick, logged once per process and counted (``IgnoredInInbox.stuck``).
    """
    why = await asyncio.to_thread(_try_restore, root, entry, back)
    if why is None:
        _pending.pop(back.staged, None)
        _blocked.discard(back.staged)
        _skipped[entry.path] = _SKIP_TICKS
        _log_once(back.outcome, back.reason, entry.path, back.error, back.errno)
    else:
        _pending[back.staged] = (entry, tries)
        _blocked.add(back.staged)
        outcome = _Outcome.REFUSED if why == _FOLDER_NOT_PLAIN else _Outcome.IGNORED
        _log_once(outcome, why, back.staged)
    return _Step(taken=False)


async def _wait_or_give_back(
    root: Path, entry: _Entry, held: _Held, *, fresh: bool, tries: int
) -> _Step:
    """A held file waits staged for another check, or after the last one goes back to the inbox."""
    _seen.pop(entry.path, None)
    if tries < _EXCLUSIVE_TRIES:
        _pending[held.staged] = (entry, tries)
        return _Step(taken=fresh)  # a file that just left the inbox ends the tick
    return await _give_back(root, entry, _GiveBack(held.staged, _Outcome.IGNORED, _IN_USE), tries)


def _release_hold_of(stage: asyncio.Future[_Staged]) -> None:
    """Close the hold of a staging whose caller was cancelled before it could take it over."""
    if not stage.cancelled() and stage.exception() is None:
        stage.result().hold.close()


async def _attempt(owner: int, root: Path, entry: _Entry, resume: Path | None) -> _Step:
    """Try to take one file: from the inbox (``resume`` is ``None``) or from where it waits staged."""
    tries = _pending[resume][1] if resume is not None else 0
    # The worker thread keeps running if this task is cancelled: shield it, and close the hold it
    # ends up with, or the staged file stays locked until the process ends.
    stage = asyncio.ensure_future(asyncio.to_thread(_stage, root, entry, resume))
    try:
        staged = await asyncio.shield(stage)
    except asyncio.CancelledError:
        stage.add_done_callback(_release_hold_of)
        raise
    except _NotReady as not_ready:
        _skipped[entry.path] = _SKIP_TICKS
        _log_once(not_ready.outcome, not_ready.reason, entry.path)
        return _Step(taken=False)
    except _Held as held:
        return await _wait_or_give_back(root, entry, held, fresh=resume is None, tries=tries + 1)
    except _GiveBack as back:
        _seen.pop(entry.path, None)
        return await _give_back(root, entry, back, tries)
    except DocumentRefusedError as exc:
        _forget(entry, resume)
        _log(_Outcome.REFUSED, None, None, exc.reason)
        return _Step(taken=True)
    _forget(entry, resume)
    try:
        job_id = await _enqueue(owner, root, entry, staged)
    except _GiveBack as back:
        return await _give_back(root, entry, back, tries)
    return _Step(taken=True, job_id=job_id)


def _forget(entry: _Entry, resume: Path | None) -> None:
    """The file is settled: it no longer waits in the inbox table or the held table."""
    _seen.pop(entry.path, None)
    if resume is not None:
        _pending.pop(resume, None)
        _blocked.discard(resume)


def _due(candidates: Iterable[_Entry]) -> list[_Entry]:
    """The candidates not skipped this tick; a skipped one counts the tick off."""
    due: list[_Entry] = []
    for entry in candidates:
        remaining = _skipped.get(entry.path, 0)
        if remaining <= 0:
            due.append(entry)
        elif remaining == 1:
            del _skipped[entry.path]
        else:
            _skipped[entry.path] = remaining - 1
    return due


async def intake_once(now: datetime) -> int | None:
    """Take at most one stable file of the inbox and turn it into a job.

    It does nothing while the idle gate says busy, a conversation is open, or no owner is ready (it
    then touches no folder and no file). The first call that gets past those makes the folders, and
    every call checks they are real folders before it moves or deletes anything. Candidates are tried
    oldest first until one leaves the inbox; a file whose rename fails is skipped for a few ticks.

    Args:
        now: The current time, passed in so a test drives the idle gate with a fake clock.

    Returns:
        The new job's id (a refused job has one too), or ``None`` when nothing was taken: busy,
        nothing stable yet, no owner, a fixed folder that is a link, files another process still
        holds, or a file that was deleted before a job could hold it (an unreadable file, bytes a
        live job already holds). A file with no format rule, or over its cap, is never taken: it
        stays in the inbox (see ``ignored_in_inbox``).
    """
    if not idle_gate.is_idle(now) or await has_open_record():
        return None
    owner = await get_ready_owner()
    if owner is None:
        return None
    root = settings.documents_dir
    scan = await asyncio.to_thread(_scan, root, _seen, frozenset(_pending))
    if not scan.folders_ok:
        _log_once(_Outcome.REFUSED, _FOLDER_NOT_PLAIN, root)
        return None
    _seen.clear()
    _seen.update(scan.seen)
    _note(scan)
    work: list[tuple[_Entry, Path | None]] = [
        (entry, staged) for staged, (entry, _) in list(_pending.items())
    ]
    work += [(entry, None) for entry in _due(scan.candidates)]
    for entry, resume in work:
        step = await _attempt(owner, root, entry, resume)
        if step.taken:
            return step.job_id
    return None
