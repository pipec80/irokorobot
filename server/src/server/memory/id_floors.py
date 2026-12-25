"""An id is handed out once, a restore included (Plan 0097).

The deletion register and the queue's folders name rows by their integer id. A restored database
goes on counting from where its backup stopped, so it would hand out again the ids of rows made
after it, and a later restore of a newer backup would then delete, by a register line, a row
nobody forgot. So a restore raises ``sqlite_sequence`` above what both histories had reached.
"""

from __future__ import annotations

from contextlib import closing
import logging
import shutil
import sqlite3
from typing import TYPE_CHECKING, Final

from server import db

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

__all__ = ["SANE_ID_LIMIT", "UNKNOWN_HISTORY_GAP", "raise_id_floors", "read_sequences"]

logger = logging.getLogger(__name__)

#: Added to every count when the database that was in place cannot say how far it had counted:
#: far more rows than a household makes between two backups, and nothing beside what fits in an id.
UNKNOWN_HISTORY_GAP: Final = 1_000_000
#: No household gets near it: a larger count is damage, not history, and taking it over would
#: leave no id to hand out.
SANE_ID_LIMIT: Final = 2**53

# The sidecars that hold writes; ``-shm`` is only an index that SQLite rebuilds.
_WITH_ITS_WRITES: Final = ("", "-wal", "-journal")


def read_sequences(database: Path, scratch: Path) -> dict[str, int] | None:
    """How far a database that nobody else has open had counted; it is left as it is.

    It is read from a copy, so that its last writes count, those only in its ``-wal`` included,
    and not a byte of it or of its sidecars changes. Blocking.

    Args:
        database: The database, absolute.
        scratch: A folder for the copy; the caller removes it.

    Returns:
        ``sqlite_sequence`` by table, or ``None`` when there is no database, it cannot be read or
        it holds a count above :data:`SANE_ID_LIMIT`.
    """
    if not database.is_file():
        return None
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        for suffix in _WITH_ITS_WRITES:
            source = database.with_name(database.name + suffix)
            if source.is_file():
                shutil.copyfile(source, scratch / source.name)
        with closing(sqlite3.connect(scratch / database.name)) as copy:
            rows = copy.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
    except (OSError, sqlite3.Error) as exc:
        logger.warning("The ids of the previous database are unknown (%s)", type(exc).__name__)
        return None
    counted = {str(name): seq for name, seq in rows if isinstance(seq, int)}
    if any(seq > SANE_ID_LIMIT for seq in counted.values()):
        logger.warning("The ids of the previous database are beyond any real count")
        return None
    return counted


async def raise_id_floors(floors: Mapping[str, int], *, gap: int) -> None:
    """Make every AUTOINCREMENT table go on above ``floors``, in one durable transaction.

    Args:
        floors: The highest id already used, by table; a table it does not name keeps its own.
        gap: Added on top of each of them.
    """
    async with db.transaction(durable=True) as conn:
        cursor = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%AUTOINCREMENT%'"
        )
        tables = [str(row[0]) for row in await cursor.fetchall()]
        await cursor.close()
        for table in tables:
            cursor = await conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,))
            row = await cursor.fetchone()
            await cursor.close()
            floor = max(0 if row is None else int(row[0]), floors.get(table, 0)) + gap
            if row is None and floor > 0:  # a table nothing was ever inserted into
                await conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, floor)
                )
            elif row is not None:
                await conn.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (floor, table)
                )
