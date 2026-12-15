"""The safe filesystem steps of the document inbox (Plan 0093 Task 2, threat model T1 to T5).

The intake (``document_inbox``) decides *what* to do with a dropped file; this module is *how* to
touch the disk without being fooled by the person who wrote the folder:

* **What is a plain file or folder.** Only a regular file with one name, or a real folder, counts.
  A symbolic link, a Windows junction or any other reparse point, a hard link and a special file
  are never plain (``is_plain_file``, ``is_plain_dir``). Every check is an ``lstat``, which looks at
  the entry itself and never at what it points to.
* **Moving a file.** ``rename`` takes a file out of the inbox and ``restore`` puts it back where it
  came from without replacing anything: the intake gives a file back instead of deleting it
  whenever its own doubt or bug is the reason it cannot go on.
* **Holding a file.** ``hold`` keeps every other process from writing to or deleting a staged file
  while it is hashed and gated, and tells a sharing violation (``FileInUseError``) from any other
  error. On Windows a rename succeeds when the other handle allows ``FILE_SHARE_DELETE``, and that
  writer could change the bytes after they were hashed; elsewhere a rename does not care who holds
  a file, so ``hold`` does nothing there and the intake's two-poll stability rule is all that
  guards a copy.
* **Deleting.** Only a direct child of the queue folder, never through a link. ``discard_staged``
  removes one entry (a file, a link, a junction, an empty folder) and never lists a folder:
  nothing under a staging name is walked. ``discard_job_folder`` removes ``queue/<job_id>/`` with
  what the server put in it, to a bounded depth, removing every link or junction as an entry.
* **Names.** ``clean_name`` and ``safe_suffix`` turn a hostile name into text safe to store and a
  suffix safe to keep; ``sha256_of`` reads in chunks.

Nothing here logs: every function returns or raises, and the caller logs closed fields (an
``OSError``'s text carries the path).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import cache
import hashlib
import re
import stat
import sys
from typing import TYPE_CHECKING, Final
import unicodedata

if TYPE_CHECKING:
    import os
    from pathlib import Path

__all__ = [
    "FALLBACK_NAME",
    "MAX_NAME_CHARS",
    "FileInUseError",
    "Hold",
    "NotPlainFolderError",
    "clean_name",
    "close_handle",
    "discard_empty_job_folder",
    "discard_job_folder",
    "discard_staged",
    "hold",
    "is_plain_dir",
    "is_plain_file",
    "open_handle",
    "plain_dir_or_absent",
    "rename",
    "restore",
    "safe_suffix",
    "sha256_of",
]

#: The longest file name a job keeps (the column of migration 026 holds 255 characters).
MAX_NAME_CHARS: Final = 255
#: The name a job keeps when nothing printable is left of the original.
FALLBACK_NAME: Final = "Documento"

_SUFFIX: Final = re.compile(r"\.[a-z0-9]{1,8}")
_HASH_CHUNK: Final = 1_048_576
#: How deep a job folder is walked when it is deleted; a deeper one is left and reported as an error.
_MAX_DEPTH: Final = 8
# The Win32 constants of ``CreateFileW`` and the two errors that mean "someone else holds it".
_GENERIC_READ: Final = 0x80000000
_SHARE_READ: Final = 0x1
_OPEN_EXISTING: Final = 3
_FILE_ATTRIBUTE_NORMAL: Final = 0x80
_INVALID_HANDLE: Final = ctypes.c_void_p(-1).value
_IN_USE_ERRORS: Final = frozenset({32, 33})  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
# A plain ``bool``: testing ``sys.platform`` itself makes the type checkers drop a branch.
_ON_WINDOWS: Final[bool] = sys.platform == "win32"


class FileInUseError(OSError):
    """Another process holds the file open in a way that refuses this open (a sharing violation)."""


class NotPlainFolderError(OSError):
    """A folder the server writes into exists but is a link, a junction, a file or another entry."""


def _is_link_or_reparse(info: os.stat_result) -> bool:
    """Whether *info* (an ``lstat``) is a symbolic link or has the reparse-point attribute."""
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def is_plain_file(info: os.stat_result) -> bool:
    """Whether *info* (an ``lstat``) is a regular file with one name and no reparse point."""
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _is_link_or_reparse(info)


def is_plain_dir(path: Path) -> bool:
    """Whether *path* is a real folder: not a link, a junction or any other reparse point.

    Returns:
        ``False`` for a missing path, a file, a link or a junction.
    """
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _is_link_or_reparse(info)


def plain_dir_or_absent(path: Path) -> bool:
    """Whether *path* is a real folder, ``False`` when nothing is there, an error for anything else.

    The guard before the server writes into ``queue/<job_id>/``: it never writes through a link, a
    junction or a file that took the folder's name.

    Raises:
        NotPlainFolderError: If something that is not a real folder has that name.
        OSError: If the entry cannot be looked at for another reason.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(info.st_mode) and not _is_link_or_reparse(info):
        return True
    raise NotPlainFolderError("an entry that is not a real folder has the name of a job folder")


def clean_name(raw: str) -> str:
    """The original name without control characters, spaces collapsed, capped for the column."""
    printable = "".join(c for c in raw if not unicodedata.category(c).startswith("C"))
    return " ".join(printable.split())[:MAX_NAME_CHARS] or FALLBACK_NAME


def safe_suffix(raw: str) -> str:
    """The lower-cased suffix when it is short and plain, else nothing (the rule then refuses it)."""
    lowered = raw.lower()
    return lowered if _SUFFIX.fullmatch(lowered) else ""


def sha256_of(path: Path) -> str:
    """The file's SHA-256, read in chunks (a scan may be 300 MB).

    Raises:
        OSError: If the file cannot be read.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def rename(source: Path, target: Path) -> None:
    """Move a file within one volume: the one step that takes a file out of the inbox.

    On Windows the rename fails (``PermissionError``) while another process holds the file open
    without ``FILE_SHARE_DELETE``, so a file still being copied by most tools is not taken. It is
    not a guarantee: ``hold`` closes the rest.

    Raises:
        OSError: If the move fails (the file stays where it was).
    """
    source.rename(target)


def restore(staged: Path, original: Path) -> bool:
    """Move *staged* back to *original*, the path it came from, without replacing anything.

    Windows refuses a rename onto an existing name; elsewhere the name is checked first, which
    leaves a window the owner's own folder is the only one to open.

    Returns:
        ``True`` when the file is back, ``False`` when anything already has that name (a dangling
        link too) or the move failed: the file then stays where it is.
    """
    try:
        original.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False
    try:
        staged.rename(original)
    except OSError:
        return False
    return True


# The Win32 calls live in one platform block, so the type checkers skip it off Windows (as
# document_extract does for its Job Object).
if sys.platform == "win32":

    @cache
    def _kernel32() -> ctypes.CDLL:
        """``kernel32`` with the prototypes this module uses, built once."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        return kernel32

    def _last_error() -> OSError:
        """The error of the last failed Win32 call: ``FileInUseError`` for winerror 32/33."""
        code = ctypes.get_last_error()
        error = ctypes.WinError(code)
        if code in _IN_USE_ERRORS:
            return FileInUseError(error.errno, error.strerror)
        return error

else:

    def _kernel32() -> ctypes.CDLL:
        """``kernel32`` exists on Windows only."""
        raise OSError("kernel32 exists on Windows only")

    def _last_error() -> OSError:
        """No Win32 error exists off Windows."""
        return OSError("CreateFileW exists on Windows only")


def open_handle(path: Path, access: int, share: int) -> int:
    """Open *path* with ``CreateFileW`` and return the handle (Windows only).

    Args:
        path: The existing file.
        access: The Win32 access mask (``GENERIC_READ``, ...).
        share: The Win32 share mode: what other handles may do while this one is open.

    Raises:
        FileInUseError: If another handle refuses this access or this share mode (winerror 32/33).
        OSError: For any other failure (the error code is the only thing worth logging).
    """
    kernel32 = _kernel32()
    handle = kernel32.CreateFileW(
        str(path), access, share, None, _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None
    )
    if handle in (None, _INVALID_HANDLE):
        raise _last_error()
    return int(handle)


def close_handle(handle: int) -> None:
    """Close a handle made by ``open_handle`` (Windows only)."""
    _kernel32().CloseHandle(handle)


class Hold:
    """What ``hold`` returns: closing it lets every other process at the file again."""

    def __init__(self, handle: int | None) -> None:
        self._handle = handle

    def close(self) -> None:
        """Close the handle; calling it again does nothing."""
        handle, self._handle = self._handle, None
        if handle is not None:
            close_handle(handle)


def hold(path: Path) -> Hold:
    """Keep every other process from writing to or deleting *path* until the hold is closed.

    Windows only: the file is opened for reading with a share mode of ``FILE_SHARE_READ`` alone, so
    a handle that can write (or one that could delete) fails the open, the file cannot change under
    the hash and the gate, and a read-only handle of a viewer or an indexer does not block it. The
    hold itself denies rename and delete, so it must be closed before the file is moved or deleted.
    Elsewhere nothing is held: a rename does not care who holds a file there.

    Raises:
        FileInUseError: If another process holds the file open for writing or deleting.
        OSError: For any other failure to open it.
    """
    if not _ON_WINDOWS:
        return Hold(None)
    return Hold(open_handle(path, _GENERIC_READ, _SHARE_READ))


def _remove_tree(path: Path, depth: int) -> None:
    """Delete *path* itself and, for a real folder only, what is inside it.

    A link, a junction or another reparse point is removed as an entry and never listed, so what
    it points at is untouched.

    Raises:
        OSError: If an entry cannot be deleted, or the folder is deeper than ``_MAX_DEPTH``.
    """
    info = path.lstat()
    if _is_link_or_reparse(info):
        # A junction is a folder entry (``rmdir``); a file or folder symlink is ``unlink``.
        if stat.S_ISDIR(info.st_mode):
            path.rmdir()
        else:
            path.unlink()
    elif stat.S_ISDIR(info.st_mode):
        if depth >= _MAX_DEPTH:
            raise OSError("folder too deep to delete")
        for child in list(path.iterdir()):
            _remove_tree(child, depth + 1)
        path.rmdir()
    else:
        path.unlink()


def _is_direct_child(queue_root: Path, path: Path) -> bool:
    """Whether *path* names a direct child of *queue_root*, compared on the paths as written.

    No ``..`` part and no ``resolve``: no link is followed to decide.
    """
    return ".." not in path.parts and path.absolute().parent == queue_root.absolute()


def discard_staged(queue_root: Path, path: Path) -> bool:
    """Delete one staged entry, a direct child of the queue folder, as an entry and nothing more.

    A file, a link or a junction goes (a junction with ``rmdir``, its target untouched); a real
    folder only when it is empty, because nothing under a staging name is ever walked: whoever put
    it there may keep changing what is inside.

    Args:
        queue_root: The queue folder (it must be a real folder).
        path: The ``.staging-*`` entry.

    Returns:
        ``True`` when *path* is gone, ``False`` when it was refused or could not be deleted.
    """
    if not _is_direct_child(queue_root, path) or not is_plain_dir(queue_root):
        return False
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            path.rmdir()
        else:
            path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def discard_job_folder(queue_root: Path, path: Path) -> bool:
    """Delete ``queue/<job_id>/`` and what the server put in it, to a bounded depth.

    Every entry is checked with ``lstat`` first and a link or junction is removed as an entry, never
    listed. Use it for a job's own folder only; a staged entry goes through ``discard_staged``.

    Args:
        queue_root: The queue folder (it must be a real folder).
        path: A direct child of it.

    Returns:
        ``True`` when *path* is gone, ``False`` when it was refused or could not be deleted.
    """
    if not _is_direct_child(queue_root, path) or not is_plain_dir(queue_root):
        return False
    try:
        _remove_tree(path, 0)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def discard_empty_job_folder(queue_root: Path, path: Path) -> bool:
    """Delete ``queue/<job_id>/`` of a job that was cancelled, but only when nothing is in it.

    A real folder goes only when it is empty (what is in a folder the server did not fill is not
    its to delete); a link, a junction or a file that took the name is removed as an entry and never
    listed. Nothing is walked.

    Args:
        queue_root: The queue folder (it must be a real folder).
        path: A direct child of it.

    Returns:
        ``True`` when *path* is gone, ``False`` when it was refused, was not empty or could not be
        deleted.
    """
    if not _is_direct_child(queue_root, path) or not is_plain_dir(queue_root):
        return False
    try:
        if plain_dir_or_absent(path):
            path.rmdir()
            return True
    except NotPlainFolderError:
        return discard_staged(queue_root, path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True
