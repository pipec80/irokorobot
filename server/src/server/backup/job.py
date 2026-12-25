"""The automatic backups: once a day, and before a migration (Plan 0097).

Both run only with ``BACKUP_ENABLED`` on (the server's start decides), and neither ever creates a
repository (D-11): with the drive unplugged they fail, and the daily job tries again the next
hour. The daily job works only while nobody is talking to the robot.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Final

from server import db
from server.backup.run import advice, backup_running, last_backup_at, run_backup
from server.cognition.clock import utc_now
from server.exceptions import BackupError, BackupFailure
from server.idle_gate import idle_gate

__all__ = ["backup_before_migration", "start_background_job", "stop_background_job"]

logger = logging.getLogger(__name__)

_DUE_AFTER: Final = timedelta(hours=24)
_STALE_AFTER: Final = timedelta(days=3)
_INTERVAL_S: Final = 3600.0
# Due, but somebody was talking: a household that talks at every hour must still be backed up.
_BUSY_RETRY_S: Final = 60.0

_task: asyncio.Task[None] | None = None


def _is_due(last: datetime | None, now: datetime) -> bool:
    """A day passed, or nothing to trust: a success "in the future" means the clock was moved."""
    return last is None or not timedelta() <= now - last < _DUE_AFTER


def _automatic_advice(reason: BackupFailure) -> str:
    """The advice for a backup nobody asked for: it never creates the repository (D-11)."""
    if reason is BackupFailure.REPOSITORY_MISSING:
        return (
            f"{advice(reason)} Si nunca respaldaste, corre «just backup» con el servidor apagado."
        )
    return advice(reason)


def _log_failure(reason: BackupFailure, what: str) -> None:
    """The one ERROR record of a failed try."""
    logger.error(
        "No se hizo el respaldo (%s). %s Se vuelve a intentar en una hora.",
        what,
        _automatic_advice(reason),
        extra={"event": "backup.failed", "reason": reason.value},
    )


async def _run_once() -> float:
    """Back up if it is due and nobody is talking.

    Never raises for a failed backup, so the loop goes on.

    Returns:
        The seconds to wait before looking again.
    """
    try:
        now = utc_now()
        if not _is_due(await last_backup_at(), now):
            return _INTERVAL_S
        if not idle_gate.is_idle(now):
            return _BUSY_RETRY_S
        snapshot_id = await run_backup(now=now)
    except BackupError as exc:
        _log_failure(exc.reason, exc.reason.value)
    except Exception as exc:
        # The class only: the message may name a path or hold household text.
        _log_failure(BackupFailure.FAILED, type(exc).__name__)
    else:
        logger.info("Respaldo guardado (%s)", snapshot_id[:8], extra={"event": "backup.saved"})
    return _INTERVAL_S


async def _warn_if_stale() -> None:
    """Say once, at the start, that the last backup is older than three days."""
    try:
        last = await last_backup_at()
    except Exception as exc:
        logger.warning("Last backup unknown (%s)", type(exc).__name__)
        return
    if last is None or (age := utc_now() - last) <= _STALE_AFTER:
        return
    logger.warning(
        "El último respaldo es de hace %d días: conecta el disco de respaldo.",
        age.days,
        extra={"event": "backup.stale"},
    )


async def _loop() -> None:
    """Look at once, then again after whatever the last look asked for."""
    await _warn_if_stale()
    while True:
        await asyncio.sleep(await _run_once())


async def backup_before_migration(*, now: datetime) -> None:
    """Save an existing database that is about to be migrated, before it is touched.

    Call it between ``open_db`` and ``run_migrations``. A database that is new (version 0) or
    already current has nothing to save.

    Args:
        now: The instant of this backup (timezone-aware).

    Raises:
        RuntimeError: When the backup fails: the start must stop. The message is for the owner,
            in Spanish, and names both ways out.
    """
    cursor = await db.get_conn().execute("PRAGMA user_version")
    row = await cursor.fetchone()
    await cursor.close()
    version = 0 if row is None else int(row[0])
    if not 0 < version < db.latest_schema_version():
        return
    logger.info("Respaldo previo a la actualización de la base de datos")
    try:
        await run_backup(now=now)
    except BackupError as exc:
        raise RuntimeError(
            "No se actualizó la base de datos porque no se pudo respaldar antes "
            f"({exc.reason.value}). {_automatic_advice(exc.reason)} Después vuelve a arrancar. "
            "Si quieres actualizar sin respaldo, pon BACKUP_ENABLED=false en el archivo .env."
        ) from exc


def start_background_job() -> None:
    """Schedule the daily backup loop; idempotent, needs a running event loop."""
    global _task  # noqa: PLW0603
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(), name="backup_job")
        logger.info("Backup background job started")


async def stop_background_job() -> None:
    """Stop the loop, waiting for a restic call in flight; idempotent.

    The database must still be open: a backup that ends during the stop records its success.
    """
    global _task  # noqa: PLW0603
    if _task is None:
        return
    if backup_running():
        logger.info("Hay un respaldo en curso: se espera a que termine antes de apagar.")
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    finally:
        _task = None
    logger.info("Backup background job stopped")
