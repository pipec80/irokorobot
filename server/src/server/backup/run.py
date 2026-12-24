"""One backup, from the staging folder to restic's snapshot (Plan 0097 D-4, D-11).

The daily job, the backup before a migration and `iroko-admin backup` all go through
:func:`run_backup`. A stop or a cancellation waits for the running restic call, which goes on
reading the staging folder, and only then removes the folder.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import TYPE_CHECKING, Final

from server import db
from server.backup import restic
from server.backup.snapshot import stage_snapshot, staging_folder
from server.backup.workers import finish_despite_cancel, remove_or_report
from server.exceptions import BackupFailure
from server.memory.meta import get_flag, set_flag
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

__all__ = [
    "advice",
    "backup_running",
    "last_backup_at",
    "remove_leftover_staging",
    "run_backup",
]

logger = logging.getLogger(__name__)

# The row of `meta` that says when restic last gave a snapshot id.
_LAST_OK: Final = "backup_last_ok_at"
# Every run stages into the same folder, and empties it first.
_one_run = asyncio.Lock()

# What the owner reads: why there is no backup, and what to do next. Never a path.
_ADVICE: Final = {
    BackupFailure.NOT_CONFIGURED: (
        "Revisa BACKUP_REPOSITORY y BACKUP_PASSWORD_FILE en el archivo .env: hacen falta las "
        "dos, como rutas completas y fuera de la carpeta de datos."
    ),
    BackupFailure.RESTIC_MISSING: "Instala restic, o indica en RESTIC_EXECUTABLE dónde está.",
    BackupFailure.RESTIC_TOO_OLD: "Actualiza restic a la versión 0.17.1 o a una más nueva.",
    BackupFailure.WRONG_PASSWORD: (
        "Revisa que el archivo de BACKUP_PASSWORD_FILE tenga la contraseña de ese repositorio."
    ),
    BackupFailure.REPOSITORY_MISSING: (
        "Lo más probable es que el disco no esté conectado: conecta el disco de respaldo, con la "
        "letra de siempre."
    ),
    BackupFailure.REPOSITORY_LOCKED: (
        "Cierra cualquier otro restic que use el repositorio; si no hay ninguno, desbloquéalo "
        "con «restic unlock»."
    ),
    BackupFailure.INCOMPLETE: "restic no pudo leer algún archivo: vuelve a intentarlo.",
    BackupFailure.UNHEALTHY: (
        "La copia de la base de datos o del registro de borrados no pasó la revisión: revisa la "
        "base con «just db-health»."
    ),
    BackupFailure.FAILED: (
        "Revisa el disco de respaldo y el espacio libre, y vuelve a intentarlo."
    ),
}


def advice(reason: BackupFailure) -> str:
    """What the owner should do after a backup failed for ``reason``, in Spanish.

    Args:
        reason: The closed reason.

    Returns:
        One or two sentences, with no path.
    """
    return _ADVICE.get(reason, _ADVICE[BackupFailure.FAILED])


async def last_backup_at() -> datetime | None:
    """When the last backup of this database succeeded.

    Returns:
        The aware instant; ``None`` when there is none or the stored text is not one.

    Raises:
        BrainMemoryError: If the database is not open.
    """
    stored = await get_flag(_LAST_OK)
    if stored is None:
        return None
    try:
        moment = datetime.fromisoformat(stored)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


async def remove_leftover_staging() -> None:
    """Remove what a backup killed half way left behind; a failure is reported, not raised.

    Such a copy can still hold faces and voices, so it goes at every start, with the backups on
    or off. It touches the staging folder and nothing else, and never starts restic. Call it
    before anything can stage a new copy.
    """
    if await remove_or_report(staging_folder()):
        logger.warning(
            "Se borró la copia temporal que dejó un respaldo interrumpido.",
            extra={"event": "backup.staging_leftover"},
        )


def backup_running() -> bool:
    """Whether a backup is under way in this process."""
    return _one_run.locked()


async def _has_meta() -> bool:
    """Whether the open database has ``meta``: the schema before migration 2 had none."""
    cursor = await db.get_conn().execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None


async def _save(config: restic.ResticConfig, paths: Sequence[Path], now: datetime) -> str:
    """Have restic save, and only then record the instant of the success."""
    snapshot_id = await restic.save(config, paths)
    if await _has_meta():
        await set_flag(_LAST_OK, instant_text(now))
    return snapshot_id


async def run_backup(
    *,
    now: datetime,
    create_repository: bool = False,
    on_created: Callable[[], None] | None = None,
) -> str:
    """Back up the open database and the files beside it, one run at a time.

    Args:
        now: The instant of this backup (timezone-aware).
        create_repository: Create the repository when there is none. Only a backup asked for by
            hand passes ``True`` (D-11).
        on_created: Called when this run created the repository, so a person can be told.

    Returns:
        The snapshot id.

    Raises:
        BackupError: With a closed reason; no success is recorded then.
        BrainMemoryError: If the database is not open.
    """
    config = restic.config_from_settings()
    async with _one_run:
        created = create_repository and await finish_despite_cancel(
            restic.ensure_repository(config)
        )
        if created and on_created is not None:
            on_created()
        try:
            staged = await stage_snapshot(staging_folder(), now=now)
            return await finish_despite_cancel(_save(config, staged.paths, now))
        finally:
            await remove_or_report(staging_folder())
