"""Unlink the kept originals of deleted document sources that nobody holds (Plan 0093 Task 9).

``document_originals_owed`` is the list: the hashes of the sources deleted for good, by any path.
``sweep_owed_originals`` goes through it after the deletion is durable (the deletion register, once
its transaction committed and the log was checkpointed; the alta's ``--replace``, after its own
commit and checkpoint) and at every start (``replay_register``). Only a hash the list names is ever
unlinked, never a file the database has not heard of: a lost or older database knows nothing of an
original, which is no reason to delete the owner's only copy.
"""

from __future__ import annotations

import asyncio
import logging

from server import db
from server.memory import (
    document_jobs,
    document_originals,
    document_originals_owed,
    document_store,
)
from server.settings import settings

__all__ = ["sweep_owed_originals"]

logger = logging.getLogger(__name__)


async def _unlink(sha256: str) -> bool:
    """Delete one owed original; whether none is left (a failure is logged by its type only)."""
    try:
        return await asyncio.to_thread(
            document_originals.delete_kept, settings.documents_dir, sha256
        )
    except OSError as exc:  # a link where the folder should be, a locked file: tried again later
        logger.warning("document.original delete failed: %s", type(exc).__name__)
        return False


async def sweep_owed_originals() -> int:
    """Unlink the kept originals of deleted document sources that nobody holds any more.

    A hash a stored source holds again (a re-read stores the same bytes) is no longer owed; one a
    live job holds stays owed until that job ends; any other has its original deleted, and a
    failure leaves it owed for the next start. The live jobs are read before the stored sources: a
    job goes live, then stored, so a job that stores between the two reads is seen by the second.
    Nothing is created, and no file is touched whose hash no deleted source named.

    Returns:
        How many hashes were settled (deleted, or held by a stored source).
    """
    owed = await document_originals_owed.owed_hashes()
    if not owed:
        return 0
    live = await document_jobs.live_hashes()
    stored = await document_store.stored_hashes()
    settled: set[str] = set()
    failed = 0
    for sha256 in owed:
        if sha256 in stored:
            settled.add(sha256)
        elif sha256 in live:
            continue
        elif await _unlink(sha256):
            settled.add(sha256)
        else:
            failed += 1
    if settled:
        async with db.transaction() as conn:
            await document_originals_owed.settle_in(conn, settled)
    if failed:
        logger.warning(
            "document.original waiting count=%d",
            failed,
            extra={"event": "document.original", "waiting": failed},
        )
    return len(settled)
