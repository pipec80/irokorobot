"""Waiting for a worker that cannot be stopped, and removing what it wrote (Plan 0097).

A staged copy holds household data, and for a while the faces and the voices. Cancelling the
await of a worker thread does not stop the thread: a removal started then is refused by Windows
while the thread holds a file, and the copy stays. A second Ctrl+C makes ``asyncio.run`` cancel
every task, so thread work is waited for by :func:`in_thread`, which holds the thread's own
future: that is not a task, and nothing cancels it.
"""

from __future__ import annotations

import asyncio
import contextvars
from functools import partial
import logging
import os
from pathlib import Path
import shutil
import stat
import time
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["finish_despite_cancel", "in_thread", "make_writable", "remove_or_report"]

logger = logging.getLogger(__name__)

_REMOVAL_TRIES: Final = 3
# Long enough for an antivirus or an indexer to let go of a file.
_REMOVAL_PAUSE_S = 1.0


async def finish_despite_cancel[T](work: Awaitable[T]) -> T:
    """Await ``work`` to its end even if the caller is cancelled, then pass the cancel on.

    A coroutine given here runs as a task, which a sweep of every task still cancels: what
    must reach its end inside it goes through :func:`in_thread`.

    Args:
        work: What must not be left running behind the caller's back.

    Returns:
        What ``work`` returns.

    Raises:
        asyncio.CancelledError: After ``work`` ended, when the caller was cancelled meanwhile.
    """
    running = asyncio.ensure_future(work)
    cancellation: asyncio.CancelledError | None = None
    while not running.done():
        try:
            await asyncio.wait({running})  # a cancelled wait leaves `running` alone
        except asyncio.CancelledError as exc:
            cancellation = exc
    if cancellation is None:
        return running.result()
    if not running.cancelled() and (failure := running.exception()) is not None:
        logger.warning("Backup work failed while being cancelled (%s)", type(failure).__name__)
    raise cancellation


async def in_thread[**P, T](func: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """``asyncio.to_thread`` whose await ends only when the thread did.

    Args:
        func: Blocking work.
        *args: Its arguments.
        **kwargs: Its keyword arguments.

    Returns:
        What ``func`` returns.

    Raises:
        asyncio.CancelledError: After ``func`` ended, when the caller was cancelled meanwhile.
    """
    context = contextvars.copy_context()  # the thread keeps the request id, as `to_thread` does
    call = partial(context.run, func, *args, **kwargs)
    return await finish_despite_cancel(asyncio.get_running_loop().run_in_executor(None, call))


def make_writable(folder: Path) -> None:
    """Clear the read-only marks below ``folder``; links are neither followed nor changed.

    restic puts back the Windows attributes of what it saved, the folders on the way included,
    and Windows refuses to remove anything marked read-only: a fetched copy would stay in the
    clear, and a copy of a marked folder could not be undone.

    Args:
        folder: An existing folder.

    Raises:
        OSError: If something below it cannot be listed or changed.
    """
    waiting = [folder]
    while waiting:
        with os.scandir(waiting.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    continue
                folder_bits = stat.S_IRWXU if entry.is_dir(follow_symlinks=False) else 0
                mode = entry.stat(follow_symlinks=False).st_mode
                Path(entry.path).chmod(stat.S_IMODE(mode) | stat.S_IWUSR | folder_bits)
                if folder_bits:
                    waiting.append(Path(entry.path))


def _remove(folder: Path) -> bool:
    if not folder.exists():
        return False
    failure = ""
    for attempt in range(_REMOVAL_TRIES):
        if attempt:
            time.sleep(_REMOVAL_PAUSE_S)  # a worker thread: no cancel cuts the retries short
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            failure = type(exc).__name__  # the class only: the message names a path
        if not folder.exists():
            return True
    logger.error(
        "No se pudo borrar la copia temporal del respaldo (%s). Puede tener datos del "
        "hogar: borra la carpeta backups/staging que está dentro de tu carpeta de datos.",
        failure,
        extra={"event": "backup.staging_left"},
    )
    return False


async def remove_or_report(folder: Path) -> bool:
    """Remove ``folder`` with all it holds, a few tries, to the end even if cancelled.

    A removal that fails is never silent: a closed ``backup.staging_left`` error is logged.

    Args:
        folder: The staging folder.

    Returns:
        Whether there was a folder and it is gone.

    Raises:
        asyncio.CancelledError: After the removal ended, when the caller was cancelled meanwhile.
    """
    return await in_thread(_remove, folder)
