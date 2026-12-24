"""Waiting for a worker that cannot be stopped, and removing what it wrote (Plan 0097).

A staged copy holds household data, and for a while the faces and the voices. Cancelling the
await of a worker thread does not stop the thread: a removal started then is refused by Windows
while the thread holds a file, and the copy stays.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from pathlib import Path

__all__ = ["finish_despite_cancel", "remove_or_report"]

logger = logging.getLogger(__name__)

_REMOVAL_TRIES: Final = 3
# Long enough for an antivirus or an indexer to let go of a file.
_REMOVAL_PAUSE_S = 1.0


async def finish_despite_cancel[T](work: Awaitable[T]) -> T:
    """Await ``work`` to its end even if the caller is cancelled, then pass the cancel on.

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


async def _remove(folder: Path) -> bool:
    if not folder.exists():
        return False
    failure = ""
    for attempt in range(_REMOVAL_TRIES):
        if attempt:
            await asyncio.sleep(_REMOVAL_PAUSE_S)
        try:
            await asyncio.to_thread(shutil.rmtree, folder)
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
    return await finish_despite_cancel(_remove(folder))
