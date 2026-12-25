"""One backup, from the staging folder to restic's snapshot (Plan 0097 D-4, D-11).

The daily job, the backup before a migration and `iroko-admin backup` all go through
:func:`run_backup`. A stop or a cancellation waits for the running restic call, which goes on
reading the staging folder, and only then removes the folder. The staging folder is one for every
process, so it is touched only while :mod:`server.backup.lock` is held.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import sqlite3
from typing import TYPE_CHECKING, Final

from server import db
from server.backup import restic
from server.backup.lock import backup_lock
from server.backup.snapshot import restoring_folder, stage_snapshot, staging_folder
from server.backup.workers import finish_despite_cancel, make_writable, remove_or_report
from server.exceptions import BackupError, BackupFailure, BrainMemoryError
from server.memory.meta import get_flag, set_flag
from server.restore_marker import restore_half_way
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from server.backup.snapshot import StagedSnapshot

__all__ = [
    "advice",
    "backup_running",
    "last_backup_at",
    "remove_leftover_restoring",
    "remove_leftover_staging",
    "remove_restoring",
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
        "dos, como rutas completas y fuera de la carpeta de datos, y el archivo de la contraseña "
        "tiene que existir."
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
        "Espera unos minutos y vuelve a intentarlo. Si sigue así y no hay ningún restic "
        "abierto, desbloquéalo con «restic unlock», indicándole el repositorio y el archivo de "
        "la contraseña."
    ),
    BackupFailure.INCOMPLETE: "restic no pudo leer algún archivo: vuelve a intentarlo.",
    BackupFailure.UNHEALTHY: (
        "La copia de la base de datos o del registro de borrados no pasó la revisión: no borres "
        "nada. Si la base está en la última versión, revísala con «just db-health»."
    ),
    BackupFailure.FAILED: (
        "Revisa el disco de respaldo, el espacio libre y la carpeta de datos, y vuelve a "
        "intentarlo."
    ),
    BackupFailure.CHECK_FAILED: (
        "El repositorio del disco de respaldo no pasó la revisión: vuelve a conectar el disco y "
        "repite. Si sigue así, usa otro disco."
    ),
    BackupFailure.BUSY: "Hay otro respaldo o una restauración en curso: espera a que termine.",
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


async def remove_restoring() -> None:
    """Remove the copy a restore fetched; what cannot be removed is an ERROR line.

    It is household data in the clear. The caller holds the backup lock.
    """
    folder = restoring_folder()
    if folder.is_dir():
        try:
            make_writable(folder)
        except OSError as exc:  # the removal below says what is left
            logger.warning("A fetched copy stays read-only (%s)", type(exc).__name__)
    await remove_or_report(folder)
    if folder.is_symlink() or folder.is_junction() or folder.exists():
        logger.error(
            "Quedó una copia sin cifrar de tus datos: borra la carpeta backups/restoring que "
            "está dentro de tu carpeta de datos.",
            extra={"event": "backup.restoring_left"},
        )


async def remove_leftover_restoring() -> None:
    """Remove the fetched copy that a killed restore left; a failure is reported, not raised.

    It stays while another process holds the backup lock, and while a restore is half way:
    running it again removes it.
    """
    if not restoring_folder().exists():
        return  # nothing left, so no lock file either for a server with no backups
    try:
        async with backup_lock():
            if not restore_half_way():
                await remove_restoring()
    except BackupError as exc:
        logger.warning(
            "La copia que bajó una restauración se deja como está (%s).",
            exc.reason.value,
            extra={"event": "backup.restoring_kept"},
        )


async def remove_leftover_staging() -> None:
    """Remove what a backup or a restore killed half way left behind; a failure is only reported.

    Such copies can still hold faces and voices, so they go at every start, with the backups on
    or off. It never starts restic. While another process holds the backup lock the folders are
    that process's, and stay. Call it before anything can stage a new copy.
    """
    await remove_leftover_restoring()
    if not staging_folder().exists():
        return  # nothing left, so no lock file either for a server with no backups
    try:
        async with backup_lock():
            removed = await remove_or_report(staging_folder())
    except BackupError as exc:
        logger.warning(
            "La copia temporal del respaldo se deja como está (%s).",
            exc.reason.value,
            extra={"event": "backup.staging_kept"},
        )
        return
    if removed:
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


def _files_under(folder: Path) -> list[Path]:
    return [path for path in folder.rglob("*") if path.is_file()]


async def _record_success(now: datetime) -> None:
    """Note the instant of a success. The snapshot exists whatever happens here."""
    try:
        if await _has_meta():
            await set_flag(_LAST_OK, instant_text(now))
    except (sqlite3.Error, BrainMemoryError, ValueError) as exc:  # ValueError: closed connection
        logger.warning(
            "El respaldo se guardó, pero no se pudo anotar su fecha (%s).",
            type(exc).__name__,
            extra={"event": "backup.unrecorded"},
        )


async def _save(config: restic.ResticConfig, staged: StagedSnapshot, now: datetime) -> str:
    """Have restic save, check what it read, and only then record the success."""
    staged_files = _files_under(staged.root)
    snapshot_id = await restic.save(config, staged.paths)
    # restic can answer with a good id for a snapshot that lacks a file removed under it.
    if not all(path.is_file() for path in staged_files):
        logger.warning("A staged file was gone after restic saved")
        raise BackupError(BackupFailure.INCOMPLETE)
    await _record_success(now)
    return snapshot_id


async def run_backup(
    *,
    now: datetime,
    create_repository: bool = False,
    on_created: Callable[[], None] | None = None,
    on_saved: Callable[[str], None] | None = None,
    check_repository: bool = False,
) -> str:
    """Back up the open database and the files beside it, one run at a time.

    Runs of this process wait for each other; a backup or a restore of another process is
    refused, never waited for.

    Args:
        now: The instant of this backup (timezone-aware).
        create_repository: Create the repository when there is none. Only a backup asked for by
            hand passes ``True`` (D-11).
        on_created: Called when this run created the repository, so a person can be told.
        on_saved: Called with the snapshot id as soon as the backup exists, before any check.
        check_repository: Have restic check the repository afterwards, still under the lock. Only
            a backup asked for by hand does.

    Returns:
        The snapshot id.

    Raises:
        BackupError: With a closed reason (``busy`` when another process holds the backup lock);
            no success is recorded then, unless the error comes from the check: ``on_saved`` had
            been called by then.
        BrainMemoryError: If the database is not open.
    """
    config = restic.config_from_settings()
    async with _one_run, backup_lock():
        created = create_repository and await finish_despite_cancel(
            restic.ensure_repository(config)
        )
        if created and on_created is not None:
            on_created()
        try:
            staged = await stage_snapshot(staging_folder(), now=now)
            snapshot_id = await finish_despite_cancel(_save(config, staged, now))
        finally:
            await remove_or_report(staging_folder())
        if on_saved is not None:
            on_saved(snapshot_id)
        if check_repository:
            await restic.verify(config)
        return snapshot_id
