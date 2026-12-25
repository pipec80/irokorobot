"""The mark a restore leaves beside the database while it is under way (Plan 0097).

A leaf, so that :mod:`server.db` can refuse to open the database then without knowing how a
restore works; what the file holds belongs to :mod:`server.backup.restore_moves`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from server.settings import settings

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["RESTORE_PENDING", "progress_path", "restore_half_way"]

RESTORE_PENDING: Final = "Hay una restauración a medias: ejecuta `just restore`."
_PROGRESS_FILENAME: Final = "restore-in-progress.json"


def progress_path(database: Path | None = None) -> Path:
    """The file that describes a restore that is under way, beside the database.

    Args:
        database: A database file other than the configured one.
    """
    return (database or settings.brain_db_path).resolve().parent / _PROGRESS_FILENAME


def restore_half_way(database: Path | None = None) -> bool:
    """Whether a restore is under way or was cut: nothing else may open the database then.

    Args:
        database: A database file other than the configured one.
    """
    return progress_path(database).exists()
