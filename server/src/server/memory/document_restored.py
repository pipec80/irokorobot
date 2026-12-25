"""The restored documents tree keeps nothing the restored database does not hold (Plan 0097).

A backup copies the database first and restic reads ``originals/`` and ``queue/`` afterwards, so a
snapshot can hold a file of a document stored in between. It has no row: were the document deleted
later, nothing would owe its removal and the restore would bring it back. So, once, right after a
restore, what no row holds goes from the restored tree; what was set aside is never looked at.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from server.memory import (
    document_inbox_files as files,
    document_jobs,
    document_originals,
    document_originals_owed,
    document_originals_sweep,
    document_reread,
)
from server.memory.document_inbox import STAGING_PREFIX
from server.memory.document_queue_files import QUEUE_DIR
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

__all__ = ["drop_unheld_documents"]

logger = logging.getLogger(__name__)


def _drop_queue_entries(queue: Path, live_ids: Collection[int]) -> tuple[int, int]:
    """Remove the staged files and the folders of no live job.

    Returns:
        How many files went, and how many entries would not go.
    """
    if not files.plain_dir_or_absent(queue):
        return 0, 0
    gone = left = 0
    for entry in sorted(queue.iterdir()):
        if entry.name.startswith(STAGING_PREFIX):
            held, discard = 1, files.discard_staged
        elif entry.name.isascii() and entry.name.isdecimal() and int(entry.name) not in live_ids:
            held = sum(1 for path in entry.rglob("*") if path.is_file())
            discard = files.discard_job_folder
        else:
            continue
        if discard(queue, entry):
            gone += held
        else:
            left += 1
    return gone, left


async def drop_unheld_documents() -> int:
    """Remove the originals and queue entries that neither a source nor a live job holds.

    Call it with the database open, on a tree that was just restored.

    Returns:
        How many of the backup's files went: originals, queued and staged files. Half-written
        copies and the copies made for a re-read are not counted.

    Raises:
        OSError: If ``originals/`` or ``queue/`` cannot be listed or is not a plain folder.
    """
    root = settings.documents_dir
    kept = await asyncio.to_thread(document_originals.kept_hashes, root)
    for sha256 in sorted(kept):
        await document_originals_owed.owe(sha256)
    # Keeps what a source or a live job holds; an unlink that fails is tried at every start.
    await document_originals_sweep.sweep_owed_originals()
    originals = len(kept - await asyncio.to_thread(document_originals.kept_hashes, root))
    await asyncio.to_thread(document_originals.sweep_temporaries, root)
    await document_reread.sweep_copies()
    live = {job.id for job in await document_jobs.live_jobs()}
    queued, left = await asyncio.to_thread(_drop_queue_entries, root / QUEUE_DIR, live)
    if left:
        logger.error(
            "Quedaron %d entradas restauradas en la cola de documentos sin poder borrarse.", left
        )
    return originals + queued
