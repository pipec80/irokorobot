"""The kept originals: ``originals/<sha256><suffix>`` beside the queue (Plan 0093 Task 8, D-6, D-12).

After a document is stored, the file it was read from stays on disk, for a re-read when the reader
changes. It is the only copy once the inbox file was moved, so it is a medical file at rest.
**Assumption (said, not solved):** an original at rest is protected by the same Windows account
boundary as ``data/omnibot.db``; this plan adds no encryption at rest. Within that boundary one
residual is accepted and not coded against: a process of the same account that swaps ``originals/``
for a junction in the microseconds between the folder check and the link can have one original
written through it. That attacker could read the file and the database directly, which is outside
ADR 0025's boundary; the post-move hash would show a changed file, not a changed folder.

Five things live here, all of them plain file steps (nothing parses a byte of an original: only
the child opens one by path, ADR 0042; this module hashes, ``lstat``-s, links, copies and deletes):

* **The name.** ``original_name`` is the file's SHA-256 (64 lower-case hex digits) plus a suffix of
  the gate's own table (``document_gate.rule_for``): the hash is ours, the suffix is one of a closed
  list, and nothing of the owner's file name ever reaches the disk (O1). The gate's table is the
  closed map from suffix to format: this module keeps no second, per-format map, so a suffix the
  table does not hold names nothing. One hash is one file whatever its suffix (a ``.jpg`` and a
  ``.jpeg`` of the same bytes keep one): the lookup is by hash, the suffix only names a new file.
* **Moving a checked file out of the queue** (``keep_from_queue``, the server's store). The folder
  ``originals/`` is created or checked as a real folder first, never written through a link, a
  junction or a file with its name (O4). The move is a hard link plus the removal of the queue's
  name, never a rename: a rename replaces silently on POSIX, a link refuses a name that appeared
  meanwhile on every system. **``originals/`` must be on a volume that has hard links (NTFS, ext4,
  APFS); on one that has none the link fails with an ``OSError``, which the worker logs by its type
  and answers by parking the job (retried later, never refused).** The file kept is then hashed again and must be the approved bytes, or it is deleted.
  A file already kept with the same bytes is kept and the queue's copy is deleted; other bytes
  under the name are refused loudly and nothing is replaced. The queued file must still be the one
  ``check_original`` saw: a plain file with one name and the same size, time and index (O3).
* **Copying a file in** (``copy_original``, ``iroko-admin docs add``). A temporary file in
  ``originals/`` is written, hashed while it is written, ``fsync``-ed and linked to the final name
  the same way; the owner's file is only read and never moved or deleted (O9). ``discard_copy``
  takes back what an add created when the add then fails.
* **Finishing a cut move** (``complete_interrupted_move``): a power cut between the link and the
  removal leaves one file under two names, which no plain-file look accepts; the worker's repair
  recognises it (same file, both names, the hash holds) and drops the queue's name.
* **Sweeping** (``sweep_temporaries``): a power cut leaves a half ``.<sha256>.tmp`` of a medical
  file; the worker's start-up repair deletes them (each as an entry, a link never followed).
* **Deleting** (``delete_kept``, Task 9): the original goes with the source that held it. The
  deletion register calls it after the source's deletion commits and only when no stored source
  and no live job holds the same hash (``document_originals_sweep``); this module
  only deletes the plain file of one hash, as an entry, and never another name in the folder.

``find_kept`` looks a kept original up by its hash alone, which is what a crash repair has (the
queue file may already be gone). Nothing here logs: it returns or raises, and the caller logs
closed fields (an ``OSError`` carries a path).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import os
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING, Final

from server.memory import document_inbox_files as files
from server.memory.document_gate import DocumentRefusedError, rule_for
from server.memory.document_queue_files import ORIGINAL_STEM

if TYPE_CHECKING:
    from server.memory.document_queue_files import Original

__all__ = [
    "ORIGINALS_DIR",
    "CopiedOriginal",
    "Kept",
    "OriginalChangedError",
    "OriginalConflictError",
    "complete_interrupted_move",
    "copy_original",
    "delete_kept",
    "discard_copy",
    "find_kept",
    "keep_from_queue",
    "kept_hashes",
    "original_name",
    "sweep_temporaries",
]

#: The folder below ``DOCUMENTS_DIR`` that holds the kept originals (never exported, ADR 0034).
ORIGINALS_DIR: Final = "originals"

_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_TEMP_NAME: Final = ".{sha256}.tmp"
_TEMP_PATTERN: Final = re.compile(r"\.[0-9a-f]{64}\.tmp")
_COPY_CHUNK: Final = 1_048_576
_TWO_NAMES: Final = 2  # a file with its queue name and its kept name


class Kept(StrEnum):
    """What keeping an original came to."""

    MOVED = "moved"  #: the queued file was renamed into ``originals/``
    ALREADY = "already"  #: the same bytes were kept before; the queue's copy was deleted


class OriginalConflictError(OSError):
    """Something other than this file's bytes already has its name in ``originals/``."""


class OriginalChangedError(Exception):
    """The file is no longer what was checked or hashed: it is not kept, whatever it holds now."""


@dataclass(frozen=True)
class CopiedOriginal:
    """What ``copy_original`` left in ``originals/``.

    Attributes:
        path: The kept file (never shown in a log).
        created: Whether this copy wrote it; ``False`` when the same bytes were already kept.
    """

    path: Path = field(repr=False)
    created: bool


def _closed_suffix(suffix: str) -> bool:
    """Whether *suffix* is a lower-case ASCII suffix with its dot that the gate's table holds."""
    if not suffix.startswith(".") or suffix != suffix.lower() or not suffix.isascii():
        return False
    candidate = Path(f"original{suffix}")
    if candidate.suffix != suffix:  # a separator or a second dot would change what a suffix is
        return False
    try:
        rule_for(candidate)
    except DocumentRefusedError:
        return False
    return True


def original_name(sha256: str, suffix: str) -> str:
    """The file name of a kept original: its hash and a suffix of the gate's table.

    Args:
        sha256: The file's SHA-256, 64 lower-case hex digits.
        suffix: A lower-case suffix with its dot that ``document_gate.rule_for`` knows.

    Returns:
        ``<sha256><suffix>``.

    Raises:
        ValueError: If the hash or the suffix is not of that closed form.
    """
    if not _SHA256.fullmatch(sha256):
        raise ValueError("a kept original is named by a lower-case SHA-256 hash")
    if not _closed_suffix(suffix):
        raise ValueError("a kept original keeps a suffix of the gate's table")
    return f"{sha256}{suffix}"


def _originals_folder(root: Path, *, create: bool) -> Path | None:
    """``DOCUMENTS_DIR/originals`` as a real folder, made when *create*; ``None`` if absent.

    Raises:
        NotPlainFolderError: If a link, a junction or a file has the name of either folder.
        OSError: If a folder cannot be looked at or made.
    """
    if not files.plain_dir_or_absent(root):
        if not create:
            return None
        root.mkdir(parents=True, exist_ok=True)
    folder = root / ORIGINALS_DIR
    if not files.plain_dir_or_absent(folder):
        if not create:
            return None
        folder.mkdir()
    return folder


def _same_bytes_kept(target: Path, sha256: str) -> bool:
    """Whether *target* is a plain file with one name holding exactly *sha256* (else not).

    Raises:
        OriginalConflictError: If something else has the name: a link, a second name, other bytes.
    """
    try:
        info = target.lstat()
    except FileNotFoundError:
        return False
    if not files.is_plain_file(info) or files.sha256_of(target) != sha256:
        raise OriginalConflictError("something else is kept under the name of this original")
    return True


def _is_name_of(entry: Path, sha256: str) -> bool:
    """Whether the entry's name is the name an original of this hash is kept under."""
    try:
        return entry.name == original_name(sha256, entry.suffix)
    except ValueError:  # a suffix outside the closed table
        return False


def _entry_for(folder: Path, sha256: str) -> Path | None:
    """The plain file of *folder* named by this hash with any suffix of the table, or ``None``."""
    for entry in sorted(folder.iterdir()):
        if not entry.name.startswith(sha256):
            continue
        try:
            if entry.name != original_name(sha256, entry.suffix):
                continue
            if files.is_plain_file(entry.lstat()):
                return entry
        except (ValueError, FileNotFoundError):
            continue
    return None


def _already_kept(folder: Path, sha256: str, target: Path) -> Path | None:
    """The file already kept with these bytes under any suffix, or ``None`` (one hash, one file).

    Raises:
        OriginalConflictError: If the name *target* or another suffix of the hash holds something
            else: a link, a second name, other bytes.
    """
    if _same_bytes_kept(target, sha256):
        return target
    other = _entry_for(folder, sha256)
    if other is not None and _same_bytes_kept(other, sha256):
        return other
    return None


def _link_into_place(source: Path, target: Path, sha256: str, folder: Path) -> None:
    """Give *source*'s file the name *target*, check it holds *sha256*, then drop *source*'s name.

    A hard link refuses a name that exists (``os.rename`` replaces it on POSIX), so nothing kept is
    ever overwritten, and the check is on the name the original will have. A crash between the
    link and the removal leaves two names; the temporary one is swept at the next start and a
    queue one goes with its folder.

    Raises:
        OriginalConflictError: If the name appeared meanwhile, or the file does not hold *sha256*
            (it is then deleted from *folder* and *source* stays where it was).
        OSError: If the link or the removal fails (a full disk, a volume without hard links).
    """
    try:
        os.link(source, target)
    except FileExistsError as exc:
        raise OriginalConflictError("something appeared under the name of this original") from exc
    if files.sha256_of(target) != sha256:
        files.discard_staged(folder, target)
        raise OriginalConflictError("the file kept is not the one that was hashed")
    source.unlink()


def keep_from_queue(root: Path, original: Original, sha256: str) -> Kept:
    """Move a checked queued file to ``originals/<sha256><suffix>`` (the server's store, O3, O4).

    Args:
        root: ``DOCUMENTS_DIR``.
        original: The file ``check_original`` saw: its path and its size, time and file index.
        sha256: The job's file hash, which names the kept file.

    Returns:
        ``MOVED``, or ``ALREADY`` when the same bytes were kept before under any suffix (the
        queue's copy is then deleted).

    Raises:
        OriginalChangedError: If the queued file is not plain with one name any more, or its size,
            time or index moved since it was checked: nothing is moved.
        OriginalConflictError: If other bytes, a link or a second name are kept under the name, the
            name appears during the move, or what was moved does not hash to *sha256* (it is then
            deleted again).
        NotPlainFolderError: If ``originals`` (or the documents folder) is not a real folder.
        OSError: If the move fails (disk full, another volume): the file stays where it was.
    """
    queued = original.path
    target_name = original_name(sha256, queued.suffix)
    try:
        info = queued.lstat()
    except FileNotFoundError as exc:
        raise OriginalChangedError("the queued file is gone") from exc
    if not files.is_plain_file(info) or original.signature != (
        info.st_size,
        info.st_mtime_ns,
        info.st_ino,
    ):
        raise OriginalChangedError("the queued file is not the one that was checked")
    folder = _originals_folder(root, create=True)
    if folder is None:  # create=True never returns None; the check keeps the types honest
        raise files.NotPlainFolderError("originals is not a real folder")
    if _already_kept(folder, sha256, folder / target_name) is not None:
        queued.unlink()
        return Kept.ALREADY
    _link_into_place(queued, folder / target_name, sha256, folder)
    return Kept.MOVED


def complete_interrupted_move(root: Path, queue_folder: Path, sha256: str) -> bool:
    """Finish a move that was cut between the link and the removal of the queue's name.

    The cut leaves one file under two names, ``queue/<id>/original.<ext>`` and
    ``originals/<sha256><suffix>`` (both with a link count of two), so neither is a plain file and
    a look at either refuses it. When they are the same file, hold the hash and nothing else is
    wrong, the queue's name is dropped and the kept file is whole.

    Args:
        root: ``DOCUMENTS_DIR``.
        queue_folder: The job's ``queue/<id>/`` folder.
        sha256: The job's file hash, which names the kept file.

    Returns:
        Whether the move is now complete; ``False`` leaves everything where it was.

    Raises:
        OSError: If a folder cannot be listed or a file cannot be read or unlinked.
    """
    if not files.is_plain_dir(queue_folder):
        return False
    queued = [
        entry for entry in sorted(queue_folder.iterdir()) if entry.name.startswith(ORIGINAL_STEM)
    ]
    folder = _originals_folder(root, create=False)
    if len(queued) != 1 or folder is None:
        return False
    try:
        target = folder / original_name(sha256, queued[0].suffix.lower())
        info, target_info = queued[0].lstat(), target.lstat()
    except (ValueError, FileNotFoundError):
        return False
    both_names = info.st_nlink == target_info.st_nlink == _TWO_NAMES
    if not (both_names and stat.S_ISREG(info.st_mode) and os.path.samestat(info, target_info)):
        return False
    if files.sha256_of(target) != sha256:
        return False
    queued[0].unlink()
    return True


def find_kept(root: Path, sha256: str) -> Path | None:
    """The kept original with this hash, whatever its suffix, or ``None`` (a plain file only).

    Creates nothing. A link or a second name under the right name is not an original.

    Raises:
        NotPlainFolderError: If ``originals`` is a link, a junction or a file.
        OSError: If the folder cannot be listed.
    """
    if not _SHA256.fullmatch(sha256):
        raise ValueError("a kept original is named by a lower-case SHA-256 hash")
    folder = _originals_folder(root, create=False)
    return None if folder is None else _entry_for(folder, sha256)


def kept_hashes(root: Path) -> frozenset[str]:
    """The hashes that have a kept original in ``originals/``, whatever its suffix.

    Raises:
        NotPlainFolderError: If ``originals`` is a link, a junction or a file.
        OSError: If the folder cannot be listed.
    """
    folder = _originals_folder(root, create=False)
    if folder is None:
        return frozenset()
    return frozenset(
        entry.stem
        for entry in folder.iterdir()
        if _SHA256.fullmatch(entry.stem) and _is_name_of(entry, entry.stem)
    )


def delete_kept(root: Path, sha256: str) -> bool:
    """Delete every name in ``originals/`` that is this hash's original; ``True`` once none is left.

    The server calls it once the source that held the original is deleted for good and no other
    source and no live job holds the bytes. Each name of the form ``<sha256><suffix>`` goes as an
    entry, never through a link: a plain file, a hard link (one name of a file with a second name,
    wherever the other is: a backup tool, the queue folder after a cut move; that other name is
    never touched, so its owner keeps the bytes it keeps), a symbolic link or junction (removed,
    its target left alone) and an empty folder. Any other name in ``originals/`` stays. Nothing is
    created, and a file already missing is no failure.

    Args:
        root: ``DOCUMENTS_DIR``.
        sha256: The hash that names the original, 64 lower-case hex digits.

    Returns:
        ``True`` when no name of this hash remains; ``False`` when one could not be deleted (a
        folder with something in it, a locked file) and the caller keeps the hash owed.

    Raises:
        ValueError: If *sha256* is not a lower-case SHA-256 hash.
        NotPlainFolderError: If ``originals`` is a link, a junction or a file.
        OSError: If the folder cannot be listed.
    """
    if not _SHA256.fullmatch(sha256):
        raise ValueError("a kept original is named by a lower-case SHA-256 hash")
    folder = _originals_folder(root, create=False)
    if folder is None:
        return True
    cleared = True
    for entry in sorted(folder.iterdir()):
        if _is_name_of(entry, sha256):
            # Every name is tried: one that stays must not keep the others from going.
            cleared = files.discard_staged(folder, entry) and cleared
    return cleared


def sweep_temporaries(root: Path) -> int:
    """Delete the ``.<sha256>.tmp`` half copies a crash left in ``originals/``; return how many.

    Each goes as an entry (a link is removed, never followed). Nothing is created. The worker runs
    it once at start-up; a ``docs add`` writing its own temporary at that very moment fails closed
    and is repeated by the owner.

    Raises:
        NotPlainFolderError: If ``originals`` is a link, a junction or a file.
        OSError: If the folder cannot be listed.
    """
    folder = _originals_folder(root, create=False)
    if folder is None:
        return 0
    swept = 0
    for entry in sorted(folder.iterdir()):
        if _TEMP_PATTERN.fullmatch(entry.name) and files.discard_staged(folder, entry):
            swept += 1
    return swept


def _write_temporary(source: Path, temporary: Path, sha256: str) -> None:
    """Copy *source* to *temporary*, hash it on the way and make it durable.

    Raises:
        OriginalChangedError: If the bytes copied are not the hash's.
        OSError: If a read or a write fails (disk full).
    """
    digest = hashlib.sha256()
    with source.open("rb") as reading, temporary.open("xb") as writing:
        while chunk := reading.read(_COPY_CHUNK):
            digest.update(chunk)
            writing.write(chunk)
        writing.flush()
        os.fsync(writing.fileno())
    if digest.hexdigest() != sha256:
        raise OriginalChangedError("the file changed between its hash and its copy")


def _fsync_folder(folder: Path) -> None:
    """Make the new name durable where the OS can (Windows cannot open a folder to sync it)."""
    if os.name == "nt":
        return
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def copy_original(root: Path, source: Path, sha256: str) -> CopiedOriginal:
    """Copy the owner's file to ``originals/<sha256><suffix>``; the file itself is never touched.

    The copy goes through ``.<sha256>.tmp`` in ``originals/`` (a stale one of a cut is replaced),
    is hashed while it is written and must equal *sha256*, is ``fsync``-ed and then linked to its
    name and hashed once more. A failure leaves no temporary file.

    Args:
        root: ``DOCUMENTS_DIR``.
        source: The owner's file, already read once by the extraction.
        sha256: Its SHA-256, which names the copy.

    Returns:
        The kept file and whether this call created it (``False`` when the same bytes were kept
        before, under any suffix).

    Raises:
        OriginalChangedError: If *source* does not hold *sha256* any more.
        OriginalConflictError: If other bytes, a link or a second name are kept under the name, or
            the copy does not hash to *sha256*.
        NotPlainFolderError: If ``originals`` (or the documents folder) is not a real folder.
        OSError: If the copy fails (disk full).
    """
    target_name = original_name(sha256, source.suffix.lower())
    folder = _originals_folder(root, create=True)
    if folder is None:  # create=True never returns None; the check keeps the types honest
        raise files.NotPlainFolderError("originals is not a real folder")
    target = folder / target_name
    kept = _already_kept(folder, sha256, target)
    if kept is not None:
        return CopiedOriginal(kept, created=False)
    temporary = folder / _TEMP_NAME.format(sha256=sha256)
    if not files.discard_staged(folder, temporary):
        raise OriginalConflictError("a stale temporary copy could not be removed")
    try:
        _write_temporary(source, temporary, sha256)
        _link_into_place(temporary, target, sha256, folder)
    finally:
        files.discard_staged(folder, temporary)  # a failed or cut-short copy leaves no half file
    _fsync_folder(folder)
    return CopiedOriginal(target, created=True)


def discard_copy(root: Path, copied: CopiedOriginal) -> None:
    """Take back what ``copy_original`` created (the add then failed); never what was kept before.

    A failure to delete is left to the caller's next run: it returns silently.
    """
    if not copied.created:
        return
    folder = root / ORIGINALS_DIR
    if files.is_plain_dir(folder):
        files.discard_staged(folder, copied.path)
