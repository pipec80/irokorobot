"""``iroko-admin restore``: what the owner reads and answers (Plan 0097).

The work is in :mod:`server.backup.restore`. Every line here is Spanish, says what happened and
what to do next, and holds no name, title or output of restic.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Final

from server.backup import restic, restore_moves
from server.backup.restore import (
    PreparedRestore,
    RestoreReport,
    advice,
    apply_restore,
    prepare_restore,
    restore_pending,
    restore_session,
    undo_cut_restore,
)
from server.backup.run import advice as listing_advice
from server.exceptions import BackupError, BackupFailure
from server.memory.admin_audit import validated_label
from server.memory.household_time import household_zone
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

__all__ = ["run_restore", "waiting_warning"]

logger = logging.getLogger(__name__)

_WHEN: Final = "%Y-%m-%d %H:%M"
# The rest of the household's own changes go back too; "olvídate de…" archives, so it is one.
_GOES_BACK: Final = "Lo que archivaste, corregiste o revocaste después de ese respaldo, y tu PIN,"
_HALF_WAY: Final = (
    "La restauración quedó a medias: no borres ni muevas nada, cierra cualquier programa que use "
    "tus datos y ejecuta `just restore` otra vez."
)
_UNDONE: Final = "Había una restauración a medias: se deshizo y tus datos quedaron como antes."
_WHO: Final = "Para restaurar un respaldo indica quién lo hace: `just restore --actor tu-nombre`."
_SERVER_ON: Final = "El servidor está encendido: detén `just run-server` antes de restaurar."
_INTERRUPTED: Final = "Restauración interrumpida: no se restauró nada."


@dataclass(frozen=True)
class _Order:
    """What one `restore` was asked, and how it talks to whoever asked."""

    snapshot: str | None
    actor_label: str
    now: datetime
    write_text: Callable[[str], None]
    confirm: Callable[[], bool]
    server_answers: Callable[[], bool]


def waiting_warning(waiting: int) -> str:
    """What to say about deletions an identity key still holds back."""
    return (
        f"Aviso: {waiting} borrados prometidos esperan: una clave de identidad "
        "(rol, consentimiento, perfil) los retiene. Revócala y se aplican solos."
    )


async def _list(write_text: Callable[[str], None]) -> int:
    """One line per snapshot, newest first; nothing changes."""
    try:
        found = await restic.list_snapshots(restic.config_from_settings())
    except BackupError as exc:
        write_text(f"No se pudo ver la lista ({exc.reason.value}). {listing_advice(exc.reason)}")
        return 1
    if not found:
        write_text("No hay respaldos en el disco de respaldo.")
    for snapshot in found:
        taken = snapshot.taken_at.astimezone(household_zone())
        write_text(f"{taken.strftime(_WHEN)}  {snapshot.id[:8]}")
    return 0


def _tell_what(prepared: PreparedRestore, write_text: Callable[[str], None]) -> None:
    """The date and the counts, before the owner is asked."""
    taken = prepared.taken_at.astimezone(household_zone()).strftime(_WHEN)
    days = prepared.age_days
    age = "hoy" if days == 0 else f"hace {days} día" + ("s" if days > 1 else "")
    write_text(
        f"Respaldo del {taken} ({age}); documentos guardados: {prepared.documents}; "
        f"en espera de lectura: {prepared.queued}; borrados hechos después, que se volverán a "
        f"aplicar: {prepared.deletions_to_reapply}."
    )
    if prepared.register_from_backup:
        write_text(
            "Aviso: aquí no hay registro de borrados: si borraste algo después de ese respaldo, "
            "volverá."
        )
    write_text(f"{_GOES_BACK} vuelven a como estaban ese día.")
    write_text("Tus datos de ahora se reemplazan por los del respaldo y se apartan, sin borrarse.")


def _unrecorded_line(files: int) -> str:
    """How many files of the backup no row held; a count only, never a name."""
    if files == 1:
        return (
            "1 archivo del respaldo no tenía registro y no se restauró: sigue dentro de ese "
            "respaldo."
        )
    return (
        f"{files} archivos del respaldo no tenían registro y no se restauraron: siguen dentro de "
        "ese respaldo."
    )


def _tell_restored(report: RestoreReport, write_text: Callable[[str], None]) -> None:
    """Where what was in place went, and what the owner has to do now."""
    write_text("Restauración terminada.")
    if report.aside:
        backups = settings.brain_db_path.resolve().parent / "backups"
        places = " y ".join(
            f"backups/{folder.name} (en tu carpeta de datos)"
            if folder.parent == backups
            else f"{folder.name} (en tu carpeta de documentos)"
            for folder in report.aside
        )
        write_text(
            f"Lo que había antes quedó en {places}: ahí siguen lo que habías borrado y las caras "
            "y voces de antes. Bórralo cuando compruebes que todo está bien."
        )
    write_text(
        f"{_GOES_BACK} volvieron a como estaban ese día. Revísalos; si habías cambiado el PIN, "
        "cámbialo de nuevo."
    )
    if report.reapproval:
        write_text(
            "Documentos que habías aprobado y vuelven a esperar tu aprobación: "
            f"{report.reapproval}. Mira cuáles son con `just admin docs pending` y apruébalos "
            "con `just admin docs review <número>`."
        )
    if report.unrecorded:
        write_text(_unrecorded_line(report.unrecorded))
    write_text("Vuelve a enrolar tu cara y tu voz.")
    if report.to_review:
        write_text("La base restaurada tiene detalles por revisar: mira `just db-health`.")
    references = settings.speaker_min_reference_count  # fewer and the voice is never verified
    write_text(
        "Arranca el servidor con `just run-server` y luego usa `just onboard` (cara) y "
        f"`just speaker-auth-demo --enroll` {references} {'vez' if references == 1 else 'veces'} "
        "(voz)."
    )
    if report.waiting:
        write_text(waiting_warning(report.waiting))


async def _restore(order: _Order) -> RestoreReport | None:
    """What runs while the restore is held: finish a cut one, ask, restore.

    Returns:
        The report, or ``None`` when nothing was restored and why is already said.
    """
    if await undo_cut_restore():
        order.write_text(_UNDONE)
    if not order.actor_label:
        order.write_text(_WHO)
        return None
    validated_label(order.actor_label)  # refused before a long fetch
    prepared = await prepare_restore(order.snapshot or "latest", now=order.now)
    _tell_what(prepared, order.write_text)
    if not order.confirm():
        return None
    await asyncio.sleep(0)  # a Ctrl+C pressed at the question lands here
    if order.server_answers():
        order.write_text(_SERVER_ON)
        return None
    return await apply_restore(prepared, actor_label=order.actor_label, now=order.now)


def _tell_failure(exc: Exception, write_text: Callable[[str], None], *, half_way: bool) -> None:
    """Why nothing was restored; half way, the line about that says it all."""
    if isinstance(exc, ValueError):  # the actor label; the message holds none of it
        write_text(str(exc))
        return
    reason = BackupFailure.FAILED
    if isinstance(exc, BackupError):
        reason = exc.reason
    else:  # the undo of a cut restore could not move something back
        logger.warning("Restore not undone (%s)", type(exc).__name__)
    if not half_way:
        write_text(
            f"No se restauró nada ({reason.value}). {advice(reason)} "
            "Tus datos quedaron como estaban."
        )


async def run_restore(
    *,
    snapshot: str | None,
    list_only: bool,
    actor_label: str,
    now: datetime,
    write_text: Callable[[str], None],
    confirm: Callable[[], bool],
    server_answers: Callable[[], bool],
) -> int:
    """Run ``iroko-admin restore``; a restore left half way is undone first.

    Args:
        snapshot: An id that ``--list`` shows, or ``None`` for the newest.
        list_only: Only list the snapshots.
        actor_label: Who restores; empty when the command was given no name.
        now: The instant of the restore (timezone-aware).
        write_text: Prints one line.
        confirm: Asks for the confirmation word.
        server_answers: Whether the server is on, asked right before anything moves.

    Returns:
        ``0`` on success, ``1`` on a refusal, a cancellation at the question or a failure.

    Raises:
        asyncio.CancelledError: On a Ctrl+C, once what had moved is back.
    """
    if list_only:
        return await _list(write_text)
    order = _Order(snapshot, actor_label, now, write_text, confirm, server_answers)
    report: RestoreReport | None = None
    held = False
    try:
        async with restore_session():
            held = True
            report = await _restore(order)
    except (BackupError, OSError, ValueError) as exc:
        _tell_failure(exc, write_text, half_way=held and restore_pending())
    except asyncio.CancelledError:
        if report is None and not restore_pending():
            write_text(_INTERRUPTED)
        raise
    finally:
        # Said here so that a Ctrl+C after the restore ended does not hide that it did.
        if report is not None:
            _tell_restored(report, write_text)
        elif held and restore_pending():
            stuck = restore_moves.blocked()
            write_text(advice(BackupFailure.RESTORE_STUCK) if stuck else _HALF_WAY)
    return 0 if report is not None else 1
