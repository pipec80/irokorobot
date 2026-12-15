"""The list of kept originals still owed a deletion (Plan 0093 Task 9, D-12).

A deleted document source leaves its kept original (``originals/<sha256><suffix>``) owed: the
trigger of migration 026 appends the source's hash to the ``meta`` flag ``OWED_ORIGINALS_KEY`` in
the same transaction as the delete, whatever path deleted it (the deletion register, the cascade of
its owner, the alta's ``--replace``). ``docs add`` and ``docs replace`` also owe the hash of a file
before they copy it, so a crash between the copy and the store leaves a copy the next sweep finds.
Storing a source takes its hash off the list in the same transaction (``insert_source``), so a hash
is never owed while a stored source holds it. This module is only the list; the unlinking is
``document_originals_sweep``. It imports nothing of the documents' tables, so the store can use it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from server import db
from server.memory import meta

if TYPE_CHECKING:
    from collections.abc import Collection

    import aiosqlite

__all__ = [
    "OWED_ORIGINALS_KEY",
    "owe",
    "owed_hashes",
    "parse",
    "settle_in",
]

#: The comma separated hashes; migration 026's trigger writes the same key (a test pins both).
OWED_ORIGINALS_KEY: Final = "document_originals_owed"
_SHA256: Final = re.compile(r"[0-9a-f]{64}")


def parse(value: str | None) -> list[str]:
    """The distinct hashes of a flag value, in order; anything that is not a hash is dropped."""
    names = dict.fromkeys(name for name in (value or "").split(",") if _SHA256.fullmatch(name))
    return list(names)


async def owed_hashes() -> list[str]:
    """The hashes whose original is still owed a deletion, in the order they were owed."""
    return parse(await meta.get_flag(OWED_ORIGINALS_KEY))


async def settle_in(conn: aiosqlite.Connection, settled: Collection[str]) -> None:
    """Take *settled* off the list inside the caller's transaction (what was added stays).

    The list is read again here, inside the transaction, so a hash a delete owed meanwhile is kept.
    ``insert_source`` calls it for the hash it stores.
    """
    if not settled:
        return
    owed = await owed_hashes()
    left = [sha256 for sha256 in owed if sha256 not in settled]
    if len(left) != len(owed):
        await meta.set_flag_in(conn, OWED_ORIGINALS_KEY, ",".join(left))


async def owe(sha256: str) -> None:
    """Add one hash to the list in a transaction of its own (a copy about to be made).

    Raises:
        ValueError: If *sha256* is not a lower-case SHA-256 hash.
    """
    if not _SHA256.fullmatch(sha256):
        raise ValueError("an owed original is named by a lower-case SHA-256 hash")
    async with db.transaction() as conn:
        owed = await owed_hashes()
        if sha256 not in owed:
            await meta.set_flag_in(conn, OWED_ORIGINALS_KEY, ",".join([*owed, sha256]))
