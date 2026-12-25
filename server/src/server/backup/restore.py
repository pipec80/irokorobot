"""Bring the household back from a snapshot without reviving what was forgotten (Plan 0097).

In order: fetch into ``backups/restoring/`` and check it; compare the deletion register (D-6); set
aside what is in place (D-7); copy the snapshot in and bring it up to date
(:mod:`server.backup.restore_database`). Any failure puts back what was there. The server must be
stopped, and the caller holds :func:`restore_session` around the whole thing, the undo included.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging
import os
import shutil
import sqlite3
from typing import TYPE_CHECKING, Final

from server import db
from server.backup import restic, restore_moves
from server.backup.lock import backup_lock, held_elsewhere
from server.backup.restore_database import BroughtUp, bring_up_to_date
from server.backup.restore_tree import FetchedSnapshot, read_fetched
from server.backup.run import advice as backup_advice, remove_restoring
from server.backup.snapshot import COMMISSIONING_DIR, DATABASE_FILENAME, restoring_folder
from server.backup.workers import finish_despite_cancel, make_writable
from server.exceptions import BackupError, BackupFailure, BrainMemoryError
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    record_admin_operation,
    validated_label,
)
from server.memory.deletion_register import REGISTER_FILENAME, last_seq, register_path
from server.memory.document_originals import ORIGINALS_DIR
from server.memory.document_queue_files import QUEUE_DIR
from server.memory.household_time import household_zone
from server.memory.id_floors import read_sequences
from server.restore_marker import RESTORE_PENDING
from server.settings import settings
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime
    from pathlib import Path

__all__ = [
    "RESTORE_PENDING",
    "PreparedRestore",
    "RestoreReport",
    "advice",
    "apply_restore",
    "prepare_restore",
    "restore_pending",
    "restore_session",
    "start_refusal",
    "undo_cut_restore",
]

logger = logging.getLogger(__name__)

_IN_COURSE: Final = (
    "Hay un respaldo o una restauración en curso: espera a que termine y vuelve a arrancar."
)

# What the owner reads when a restore fails; the reasons of restic itself read like a backup's.
_ADVICE: Final = {
    BackupFailure.REGISTER_CONFLICT: (
        "El registro de borrados de ahora es más corto que el del respaldo, distinto o no se "
        "puede leer: no edites deletions.jsonl y comprueba que el disco de respaldo sea el de "
        "este hogar. Si el dañado es el registro de ahora, pide ayuda: apartarlo hace volver "
        "lo que borraste después del respaldo."
    ),
    BackupFailure.RESTORE_STUCK: (
        "La restauración a medias no se puede terminar sola: los datos de antes están en "
        "backups/before-restore-…, dentro de tu carpeta de datos (y, si guardas los documentos "
        "en otro disco, en una carpeta before-restore-… junto a ellos). No borres ni muevas "
        "nada y pide ayuda. Si guardas los documentos en otro disco, conéctalo y vuelve a "
        "intentarlo."
    ),
    BackupFailure.SCHEMA_TOO_NEW: "Actualiza el servidor antes de restaurar.",
    BackupFailure.UNHEALTHY: (
        "La base de datos no pasó la revisión: prueba con un respaldo anterior, que aparece en "
        "`just restore --list`."
    ),
    BackupFailure.FAILED: (
        "Revisa el disco de respaldo, el espacio libre, la carpeta de datos y que ningún otro "
        "programa esté usando los archivos; si diste un identificador, búscalo en "
        "`just restore --list`."
    ),
    BackupFailure.DATABASE_IN_USE: (
        "La base de datos está en uso: apaga el servidor y cierra cualquier otro programa de "
        "Iroko antes de restaurar."
    ),
}


@dataclass(frozen=True)
class PreparedRestore:
    """A snapshot fetched and checked, with what the owner is told before saying yes.

    Attributes:
        fetched: Where each part of the snapshot is.
        taken_at: When the backup was made (aware).
        age_days: Whole days since then.
        documents: Kept originals in the snapshot.
        queued: Documents waiting in its queue.
        deletions_to_reapply: Deletions made after the backup, applied again by the restore.
        register_from_backup: There is no register here, so the snapshot's is used.
    """

    fetched: FetchedSnapshot
    taken_at: datetime
    age_days: int
    documents: int
    queued: int
    deletions_to_reapply: int
    register_from_backup: bool


@dataclass(frozen=True)
class RestoreReport:
    """What a restore that succeeded left behind.

    Attributes:
        aside: The folders that keep what was in place; empty when nothing was.
        waiting: Deletions an identity key still holds back (``iroko-admin`` says the same).
        reapproval: Documents that were approved and wait for the owner's approval again.
        unrecorded: Files of the backup with no row or live job, so not restored.
        to_review: The restored database has details that ``just db-health`` shows.
    """

    aside: tuple[Path, ...]
    waiting: int
    reapproval: int
    unrecorded: int
    to_review: bool


def advice(reason: BackupFailure) -> str:
    """What the owner should do after a restore failed for ``reason``, in Spanish.

    Args:
        reason: The closed reason.

    Returns:
        One or two sentences.
    """
    return _ADVICE.get(reason) or backup_advice(reason)


def restore_pending() -> bool:
    """Whether a restore was left half way: nothing else may open the database then."""
    return restore_moves.pending()


def start_refusal() -> str | None:
    """Why the server must not touch its data now, in Spanish; ``None`` when it may.

    A starting server has its port still closed, so a restore cannot see it: it is the server
    that looks, for a backup or a restore under way and for a restore left half way.
    """
    if held_elsewhere():
        return _IN_COURSE
    if not restore_moves.pending():
        return None
    return advice(BackupFailure.RESTORE_STUCK) if restore_moves.blocked() else RESTORE_PENDING


async def undo_cut_restore() -> bool:
    """Finish putting back what a restore that was cut had moved.

    Returns:
        Whether there was one.

    Raises:
        BackupError: ``restore_stuck`` if its progress cannot be trusted or followed, or
            ``database_in_use``.
        OSError: If something cannot be moved back; it can be run again.
    """
    if not restore_moves.pending():
        return False
    if restore_moves.blocked():  # before the database is even opened: nothing may change
        raise BackupError(BackupFailure.RESTORE_STUCK)
    restore_moves.require_free(settings.brain_db_path.resolve())
    restore_moves.undo()
    return True


@asynccontextmanager
async def restore_session() -> AsyncGenerator[None]:
    """Hold the restore from before the fetch to the end, the undo included.

    No backup and no other restore runs meanwhile, and no fetched copy is left behind.

    Raises:
        BackupError: ``busy`` when a backup or a restore is under way; ``failed`` when the lock
            cannot be taken.
    """
    async with backup_lock():
        try:
            yield
        finally:
            await remove_restoring()


def _complete_lines(register: Path) -> bytes:
    """The lines of a register that were written whole; empty with no file."""
    if not register.is_file():
        return b""
    content = register.read_bytes()
    return content[: content.rfind(b"\n") + 1]


def _register_choice(root: Path) -> tuple[bool, int]:
    """Which register stays, by D-6: the live one, unless there is none.

    Returns:
        Whether the snapshot's is used, and how many deletions came after the backup.

    Raises:
        BackupError: ``register_conflict`` when the live one is shorter than the snapshot's,
            differs from it on a line both have, or cannot be read.
    """
    live, saved = register_path(), root / REGISTER_FILENAME
    if not restore_moves.present(live):
        return True, 0
    try:
        last_seq(live)
    except BrainMemoryError:
        raise BackupError(BackupFailure.REGISTER_CONFLICT) from None
    ours, theirs = _complete_lines(live), _complete_lines(saved)
    if not live.is_file() or not ours.startswith(theirs):
        raise BackupError(BackupFailure.REGISTER_CONFLICT)
    return False, ours.count(b"\n") - theirs.count(b"\n")


def _prepared(fetched: FetchedSnapshot, now: datetime) -> PreparedRestore:
    from_backup, later = _register_choice(fetched.root)
    originals, queue = fetched.originals, fetched.queue
    return PreparedRestore(
        fetched=fetched,
        taken_at=fetched.taken_at,
        age_days=max((now - fetched.taken_at).days, 0),
        documents=0 if originals is None else sum(1 for _ in originals.iterdir()),
        queued=0 if queue is None else sum(1 for _ in queue.iterdir()),
        deletions_to_reapply=later,
        register_from_backup=from_backup,
    )


async def prepare_restore(snapshot: str, *, now: datetime) -> PreparedRestore:
    """Fetch a snapshot and check it; nothing of the household changes.

    Call it inside :func:`restore_session`, with the server stopped.

    Args:
        snapshot: ``latest`` or an id that ``restore --list`` shows.
        now: The instant of the restore (timezone-aware).

    Returns:
        What to tell the owner, and what :func:`apply_restore` needs.

    Raises:
        BackupError: With a closed reason; the fetched copy is removed then.
    """
    await remove_restoring()  # what an earlier restore left must not be mixed with this one
    config = restic.config_from_settings()
    folder = restoring_folder()
    complete = False
    try:
        if restore_moves.present(folder):
            raise BackupError(BackupFailure.FAILED)
        folder.mkdir(parents=True)
        await finish_despite_cancel(restic.fetch(config, snapshot, folder))
        make_writable(folder)
        prepared = _prepared(read_fetched(folder), now)
        complete = True
    except OSError as exc:
        logger.warning("Snapshot not fetched (%s)", type(exc).__name__)
        raise BackupError(BackupFailure.FAILED) from None
    finally:
        if not complete:
            await remove_restoring()
    return prepared


def _copy_file(source: str, target: str) -> None:
    """Copy one file and put it on disk before the restore goes on."""
    shutil.copyfile(source, target)
    with open(target, "rb+") as copied:
        os.fsync(copied.fileno())


def _copy_in(fetched: FetchedSnapshot, *, register: bool) -> None:
    """Put the snapshot where the server keeps each thing; every place is empty by now.

    Synchronous on purpose: a Ctrl+C then never leaves a thread writing behind the undo.
    """
    database = settings.brain_db_path.resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    _copy_file(str(fetched.root / DATABASE_FILENAME), str(database))
    if register and (saved := fetched.root / REGISTER_FILENAME).is_file():
        _copy_file(str(saved), str(register_path().resolve()))
    documents = settings.documents_dir.resolve()
    for source, target in (
        (fetched.root / COMMISSIONING_DIR, database.parent / COMMISSIONING_DIR),
        (fetched.originals, documents / ORIGINALS_DIR),
        (fetched.queue, documents / QUEUE_DIR),
    ):
        if source is not None and source.is_dir():
            shutil.copytree(source, target, copy_function=_copy_file)


async def _audit(actor_label: str, now: datetime) -> None:
    """The one row a restore leaves (D-4); it names no value."""
    await record_admin_operation(
        actor_label=actor_label,
        actor_role=AdminActorRole.BUILDER,
        operation=AdminOperationKind.CHANGE,
        target_kind=TargetKind.HOUSEHOLD_DATA,
        field_id="restore",
        target_entity_id=None,
        outcome=AdminOutcomeStatus.APPLIED,
        reason=None,
        recorded_at=instant_text(now),
    )


async def _put_back() -> None:
    """Close the restored database and undo the moves; a failure leaves them for the next run."""
    try:
        await finish_despite_cancel(db.close_db())
    finally:
        # Even when a second Ctrl+C cancels the wait above.
        try:
            if restore_moves.pending():
                restore_moves.undo()
        except (OSError, BackupError) as exc:
            logger.error("A failed restore could not be undone (%s)", type(exc).__name__)


async def _replace(prepared: PreparedRestore, actor_label: str, now: datetime) -> RestoreReport:
    """Set aside, copy, update and audit; anything short of the end is put back."""
    # Both again, or for the first time, just before moving: the owner took a while to answer.
    from_backup, _later = _register_choice(prepared.fetched.root)
    database = settings.brain_db_path.resolve()
    restore_moves.require_free(database)
    # Read before it moves, from a copy: the ids it handed out must not be handed out again.
    previous_ids = read_sequences(database, restoring_folder() / "previous-database")
    stamp = now.astimezone(household_zone()).strftime("%Y%m%d-%H%M%S")
    plan = restore_moves.plan_moves(f"before-restore-{stamp}", new_register=from_backup)
    complete = False
    try:
        restore_moves.move_aside(plan)
        _copy_in(prepared.fetched, register=from_backup)
        brought: BroughtUp = await bring_up_to_date(previous_ids, register_missing=from_backup)
        await _audit(actor_label, now)
        await db.close_db()
        await remove_restoring()
        aside = restore_moves.commit()
        complete = True
    finally:
        if not complete:
            await _put_back()
    return RestoreReport(
        aside, brought.waiting, brought.reapproval, brought.unrecorded, brought.to_review
    )


async def apply_restore(
    prepared: PreparedRestore, *, actor_label: str, now: datetime
) -> RestoreReport:
    """Replace the household's data with a prepared snapshot.

    Call it inside :func:`restore_session`, with the server stopped and the database closed.

    Args:
        prepared: From :func:`prepare_restore`.
        actor_label: Who restores, for the audit row.
        now: The instant of the restore (timezone-aware).

    Returns:
        Where what was in place is, and what still waits.

    Raises:
        BackupError: With a closed reason. What was in place is back, unless
            :func:`restore_pending` says the undo has to be run again.
        ValueError: For an actor label that the audit refuses; nothing has moved.
    """
    validated_label(actor_label)
    if db.is_open() or restore_moves.pending():
        raise BackupError(BackupFailure.FAILED)
    try:
        return await _replace(prepared, actor_label, now)
    except (OSError, sqlite3.Error, BrainMemoryError) as exc:
        # The class only, and `from None`: the message of any of them may name a path.
        logger.warning("Restore failed (%s)", type(exc).__name__)
        raise BackupError(BackupFailure.FAILED) from None
