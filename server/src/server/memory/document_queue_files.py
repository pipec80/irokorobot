"""The look at a queued original before the child opens it (Plan 0093 Task 5).

The intake leaves a file at ``queue/<job id>/original.<ext>``; the worker (and, later, the
recordings' reader and the store) must know it is still the file the job was made for before
anything reads it. ``check_original`` answers once per job and process by hashing, and after that
only by an ``lstat`` of the entry:

- the folder is a plain folder and holds exactly one ``original*``;
- the entry is a plain file with one name (not a link, not a reparse point, ``st_nlink == 1``);
- the gate (``rule_for`` and ``check_file``) still passes it, and its format is the job's;
- its SHA-256 is the job's, and its size, time and file index did not move while it was hashed.

Closed refusals only (``document_jobs.ORIGINAL_MISSING``, ``ORIGINAL_CHANGED`` or the gate's own
reason): they are the file's. An ``OSError`` that is ours (the folder cannot be listed, the file
cannot be read) is not a refusal and propagates, so the caller retries instead of refusing a
document for a failure of the machine.

What the look does not see: an in-place rewrite of the same length that puts the old modification
time back (the signature of a cached original is its size, time and file index), and a swap
between this look and the child's own open. The folder belongs to the server's own user, the child
runs ``check_file`` again on every batch, and the store re-hashes before it keeps a file (Task 8).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from server.memory import document_inbox_files as files
from server.memory.document_gate import DocumentRefusedError, FormatRule, check_file, rule_for
from server.memory.document_jobs import ORIGINAL_CHANGED, ORIGINAL_MISSING, DocumentJob

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "ORIGINAL_STEM",
    "QUEUE_DIR",
    "Original",
    "OriginalRefusedError",
    "check_original",
]

#: The folder below ``DOCUMENTS_DIR`` that holds ``<job_id>/`` (``document_inbox``'s queue folder).
QUEUE_DIR: Final = "queue"
#: What the intake names a queued file before its lower-cased suffix.
ORIGINAL_STEM: Final = "original"

type _Signature = tuple[int, int, int]


class OriginalRefusedError(Exception):
    """The queued file cannot be read, for a closed reason that is the file's, not ours.

    Attributes:
        reason: A closed Spanish sentence (``document_jobs.REFUSAL_REASONS`` or the gate's).
    """

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason


@dataclass(frozen=True)
class Original:
    """A queued file that has been checked: where it is, its rule and what it looked like.

    Attributes:
        path: The file (never shown in a repr or a log).
        rule: Its rule from the gate.
        signature: Its size, modification time (ns) and file index when it was checked.
    """

    path: Path = field(repr=False)
    rule: FormatRule
    signature: _Signature


def _signature_of(path: Path) -> _Signature:
    """The size, modification time and file index of a plain file (an ``lstat``).

    Raises:
        OriginalRefusedError: ``ORIGINAL_MISSING`` if it is gone, ``ORIGINAL_CHANGED`` if the entry
            is not a plain file with one name.
    """
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise OriginalRefusedError(ORIGINAL_MISSING) from exc
    if not files.is_plain_file(info):
        raise OriginalRefusedError(ORIGINAL_CHANGED)
    return info.st_size, info.st_mtime_ns, info.st_ino


def _find_original(folder: Path) -> Path:
    """The one ``original*`` file of a job's folder.

    Raises:
        OriginalRefusedError: ``ORIGINAL_MISSING`` for no folder or no file, ``ORIGINAL_CHANGED``
            for a folder that is a link or holds two.
        OSError: If the folder cannot be listed (ours to retry, not the file's fault).
    """
    try:
        present = files.plain_dir_or_absent(folder)
    except files.NotPlainFolderError as exc:
        raise OriginalRefusedError(ORIGINAL_CHANGED) from exc
    if not present:
        raise OriginalRefusedError(ORIGINAL_MISSING)
    found = sorted(child for child in folder.iterdir() if child.name.startswith(ORIGINAL_STEM))
    if not found:
        raise OriginalRefusedError(ORIGINAL_MISSING)
    if len(found) > 1:
        raise OriginalRefusedError(ORIGINAL_CHANGED)
    return found[0]


def _gate_again(path: Path, job: DocumentJob) -> FormatRule:
    """The file's rule, after ``check_file`` has passed it once more.

    Raises:
        OriginalRefusedError: With the gate's reason, ``ORIGINAL_CHANGED`` for another format than
            the job's, or ``ORIGINAL_MISSING`` if it vanished meanwhile.
        OSError: If the gate could not read it (ours to retry, not the file's fault).
    """
    try:
        rule = rule_for(path)
        check_file(path, rule)
    except DocumentRefusedError as exc:
        cause = exc.__cause__
        if isinstance(cause, FileNotFoundError):
            raise OriginalRefusedError(ORIGINAL_MISSING) from exc
        if isinstance(cause, OSError):
            raise cause from exc
        raise OriginalRefusedError(exc.reason) from exc
    if rule.stored != job.format:
        raise OriginalRefusedError(ORIGINAL_CHANGED)
    return rule


def check_original(root: Path, job: DocumentJob, known: Original | None) -> Original:
    """Check a job's original; a file seen before and unchanged by ``lstat`` is not hashed again.

    Blocking (it hashes up to 300 MB): run it in a thread.

    Args:
        root: ``DOCUMENTS_DIR``.
        job: The job whose ``queue/<id>/original.*`` is looked at.
        known: What an earlier look of this process found, or ``None``.

    Returns:
        *known* itself when the entry is the same plain file; otherwise a fresh ``Original``.

    Raises:
        OriginalRefusedError: With the closed reason the job ends with.
        OSError: For a read error of ours (not a refusal).
    """
    path = _find_original(root / QUEUE_DIR / str(job.id))
    signature = _signature_of(path)
    if known is not None and known.path == path and known.signature == signature:
        return known
    rule = _gate_again(path, job)
    if files.sha256_of(path) != job.file_sha256 or _signature_of(path) != signature:
        raise OriginalRefusedError(ORIGINAL_CHANGED)  # other bytes, or it moved while hashed
    return Original(path, rule, signature)
