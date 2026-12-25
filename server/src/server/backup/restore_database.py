"""Make the database a restore put in place the household's own again (Plan 0097).

A backup is the household as it was, so what happened since must be applied to it, or must be
asked for again: the schema, the deletions for good, the ids already handed out, the approvals of
documents and the files no row holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from server import db
from server.exceptions import BackupError, BackupFailure
from server.memory.db_health import check_health, health_failed
from server.memory.deletion_register import (
    highest_ids,
    register_path,
    replay_register,
    waiting_deletions,
)
from server.memory.document_jobs import release_store_claims, return_approved_to_review
from server.memory.document_restored import drop_unheld_documents
from server.memory.id_floors import UNKNOWN_HISTORY_GAP, raise_id_floors

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["BroughtUp", "bring_up_to_date"]


@dataclass(frozen=True)
class BroughtUp:
    """What the owner has to hear about the restored database.

    Attributes:
        waiting: Deletions an identity key still holds back.
        reapproval: Documents that were approved and wait for the owner's approval again.
    """

    waiting: int
    reapproval: int


async def _raise_ids(previous_ids: Mapping[str, int] | None) -> None:
    """Go on above both histories: the previous database's and the one the register names."""
    known = previous_ids or {}
    named = highest_ids(register_path())
    floors = {
        table: max(known.get(table, 0), named.get(table, 0))
        for table in known.keys() | named.keys()
    }
    await raise_id_floors(floors, gap=UNKNOWN_HISTORY_GAP if previous_ids is None else 0)


async def bring_up_to_date(previous_ids: Mapping[str, int] | None) -> BroughtUp:
    """Open the restored database, apply what its backup does not know and check it.

    It is left open for the caller's audit row.

    Args:
        previous_ids: ``sqlite_sequence`` of the database that was in place; ``None`` when there
            was none or it could not be read.

    Returns:
        What still waits for the owner.

    Raises:
        BackupError: ``unhealthy`` for a report with faults.
        BrainMemoryError: If it cannot be opened, migrated or replayed.
        OSError: If the restored documents cannot be looked at.
    """
    await db.open_db(during_restore=True)
    await db.run_migrations()
    await replay_register()
    await _raise_ids(previous_ids)
    # As every start does: a claim saved in the backup belongs to no running store.
    await release_store_claims()
    async with db.transaction() as conn:
        reapproval = await return_approved_to_review(conn)
    await drop_unheld_documents()
    waiting = await waiting_deletions()
    if health_failed(await check_health(db.get_conn())):
        raise BackupError(BackupFailure.UNHEALTHY)
    return BroughtUp(waiting, reapproval)
