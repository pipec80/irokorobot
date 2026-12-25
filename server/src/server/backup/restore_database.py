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
from server.memory.db_health import check_health, health_damaged, health_failed
from server.memory.deletion_register import (
    highest_ids,
    register_path,
    replay_register,
    waiting_deletions,
)
from server.memory.document_jobs import release_store_claims, return_approved_to_review
from server.memory.document_restored import drop_unheld_documents
from server.memory.id_floors import SANE_ID_LIMIT, UNKNOWN_HISTORY_GAP, raise_id_floors

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["BroughtUp", "bring_up_to_date"]


@dataclass(frozen=True)
class BroughtUp:
    """What the owner has to hear about the restored database.

    Attributes:
        waiting: Deletions an identity key still holds back.
        reapproval: Documents that were approved and wait for the owner's approval again.
        unrecorded: Files of the backup that no row or live job holds, removed from the restored
            tree.
        to_review: The health check counted a fault that is not damage.
    """

    waiting: int
    reapproval: int
    unrecorded: int
    to_review: bool


async def _raise_ids(previous_ids: Mapping[str, int] | None, *, register_missing: bool) -> None:
    """Go on above both histories: the previous database's and the one the register names.

    A gap on top when either history is unknown. With no register here the database in place may
    be one made empty after a disk was lost: it reads well and says nothing of what was handed out.
    """
    known = previous_ids or {}
    named = highest_ids(register_path())
    sane = {table: row_id for table, row_id in named.items() if row_id <= SANE_ID_LIMIT}
    unknown = previous_ids is None or register_missing or len(sane) < len(named)
    floors = {
        table: max(known.get(table, 0), sane.get(table, 0)) for table in known.keys() | sane.keys()
    }
    await raise_id_floors(floors, gap=UNKNOWN_HISTORY_GAP if unknown else 0)


async def bring_up_to_date(
    previous_ids: Mapping[str, int] | None, *, register_missing: bool
) -> BroughtUp:
    """Open the restored database, apply what its backup does not know and check it.

    It is left open for the caller's audit row.

    Args:
        previous_ids: ``sqlite_sequence`` of the database that was in place; ``None`` when there
            was none or it could not be read.
        register_missing: There was no register here, so the backup's is in use.

    Returns:
        What still waits for the owner.

    Raises:
        BackupError: ``unhealthy`` for a damaged database; any other fault is only reported.
        BrainMemoryError: If it cannot be opened, migrated or replayed.
        OSError: If the restored documents cannot be looked at.
    """
    await db.open_db(during_restore=True)
    await db.run_migrations()
    await replay_register()
    await _raise_ids(previous_ids, register_missing=register_missing)
    # As every start does: a claim saved in the backup belongs to no running store.
    await release_store_claims()
    async with db.transaction() as conn:
        reapproval = await return_approved_to_review(conn)
    unrecorded = await drop_unheld_documents()
    waiting = await waiting_deletions()
    report = await check_health(db.get_conn())
    if health_damaged(report):
        raise BackupError(BackupFailure.UNHEALTHY)
    return BroughtUp(waiting, reapproval, unrecorded, health_failed(report))
