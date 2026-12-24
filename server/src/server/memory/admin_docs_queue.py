"""`iroko-admin docs queue | pending | review | cancel`: the owner's side of the loading queue.

Plan 0093 Task 7 (ADR 0043 decision 8, D-1, D-3, D-5, D-22, D-23, D-25, D-30, D-32, D-33). These are
the only admin commands that run **with the server up**: they never replay the deletion register,
never migrate and never open a long transaction. Each write is one ``BEGIN IMMEDIATE`` transaction
with its job row(s) and its audit row, opened only after the PIN, the display and ``SI``; a lock held
past the busy timeout ends in a closed message and exit ``1``; the lock that refused the write
refuses the audit row too, so that refusal has no audit row and is logged as one closed line
(``event=document.review outcome=refused reason=locked``). They write
an approval, a cancellation or the «now» mark and nothing more: the running server stores the
approved job later, and deletes the folder of an ended one (the tool never touches ``queue/``).

``queue`` and ``pending`` need no PIN and print ids, states, formats, counts and times only, never a
file name, a title or a text. ``review``, ``cancel`` and ``queue --now`` ask the owner's PIN first.
A review rebuilds the extracted text from the staged units and runs ``prepare_document`` on it: a
refusal (a code in the text) ends the job and shows its reason alone. Otherwise it shows the
report, the preview and the near-duplicate line, then asks the title, level and document date
(suggested from the file name, the folder and the first pages) and ``SI``. A version candidate asks
«reemplazar / guardar aparte» first. Every string that comes from a file passes
``document_titles.printable`` before it is printed, and an audit row holds the job id or the source
id and a closed word, never a name, a title or a text.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import logging
import sqlite3
from typing import TYPE_CHECKING, Final

from server import db
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    record_admin_operation,
    validated_label,
)
from server.memory.admin_docs import NO_PIN, Confirm, ReadText, VerifyPin, WriteText
from server.memory.admin_docs_review import (
    NAME_CHARS,
    OTHER_REREAD,
    AbandonedError,
    Answers,
    Reviewed,
    Row,
    answer_note,
    closed_reason,
    decide,
    plan_batch,
    read_back,
    row_line,
    show,
    stored_shingles,
    taken_titles,
)
from server.memory.document_extract import DocumentRefusedError
from server.memory.document_inbox import ignored_in_inbox
from server.memory.document_jobs import (
    SOURCE_GONE,
    DocumentJob,
    ExpectedJob,
    JobApproval,
    JobMovedError,
    JobState,
    JobStoringError,
    Lane,
    approve,
    finish,
    live_jobs,
    mark_now,
    recent_ended,
)
from server.memory.document_report import (
    HOLDS_A_CODE,
    NearDuplicate,
    closest_source,
    shingles,
)
from server.memory.document_reread import plan_rereads
from server.memory.document_store import (
    DocumentSource,
    sources_of,
)
from server.memory.document_titles import (
    MAX_TITLE,
    fold,
    printable,
    spanish_date,
)
from server.settings import settings
from server.timestamps import instant_text, parse_instant

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import aiosqlite

    from server.memory.document_jobs import AuditHook

logger = logging.getLogger(__name__)

__all__ = ["QUEUE_ACTIONS", "QueueRequest", "run_queue"]

#: The `docs` actions that run with the server up (``admin_cli`` skips what a writer must not do).
QUEUE_ACTIONS: Final = frozenset({"queue", "pending", "review", "cancel"})
_OPERATIONS: Final = {
    "review": AdminOperationKind.ADD,
    "cancel": AdminOperationKind.DELETE,
    "queue": AdminOperationKind.CHANGE,
}
_BUSY: Final = "SQLITE_BUSY"  # the SQLite error name of a lock held past the busy timeout
_SECONDS_IN_MINUTE: Final = 60
_MINUTES_IN_HOUR: Final = 60
_HOURS_IN_DAY: Final = 24

_BAD_LABEL: Final = (
    "La etiqueta de quien administra debe tener de 1 a 80 caracteres que se puedan imprimir."
)
_NOT_READ: Final = "Ese trabajo no está esperando revisión; mira `docs pending`."
_NOT_LIVE: Final = "Ese trabajo no está en la cola; mira `docs queue`."
_NOT_WAITING: Final = "Ese trabajo no está esperando lectura; mira `docs queue`."
_CHANGED: Final = "Ese trabajo cambió; vuelve a revisarlo."
_STORING: Final = "Ese trabajo ya se está guardando."
_LOCKED: Final = (
    "La base de datos está ocupada ahora; no se escribió nada. Prueba de nuevo en un rato."
)
_TITLE_TAKEN_NOW: Final = "Ese título ya lo tiene otro documento; vuelve a revisarlo."
_GIVE_UP: Final = "Demasiados intentos: no se aprobó nada."
_NEEDS_JOB: Final = "review necesita el número del trabajo, --all o --rereads."
_NO_ORIGINAL: Final = "sin original: vuelve a dejar el archivo"
# The ids shown under «Sin original»: the count is always complete, a long list is not.
_NO_ORIGINAL_SHOWN: Final = 20
_NO_ESTIMATE: Final = "sin estimación"
_NIGHT_WAIT: Final = "espera la ventana nocturna"
_NIGHT_READ: Final = "sin estimación (se lee de noche)"
_NOW_READING: Final = "leyendo ahora, sin estimación"
_NOW_QUEUED: Final = "sin estimación (espera su turno)"
# ``created_at`` is the only start the job row keeps: ``updated_at`` moves with every unit staged,
# so no column says when reading began. The light lane starts at once, so its wait is short; the
# heavy lane may wait all day for the night, so it gets no estimate at all.
_ESTIMATE_RULE: Final = (
    "Estimación del carril ligero: lo transcurrido desde que entró en la cola por las unidades "
    "que faltan, entre las leídas. El carril pesado no tiene: se lee en la ventana de la noche."
)
_STATES: Final = {
    JobState.QUEUED: "en espera",
    JobState.READING: "leyendo",
    JobState.READ: "lista para revisar",
    JobState.APPROVED: "aprobada, falta guardarla",
    JobState.REFUSED: "rechazado",
    JobState.CANCELLED: "cancelado",
}
_LANES: Final = {Lane.LIGHT: "ligero", Lane.HEAVY: "pesado"}


@dataclass(frozen=True)
class QueueRequest:
    """One `docs queue | pending | review | cancel` invocation, free of argparse."""

    action: str
    actor_label: str
    job_id: int | None = None
    now_job: int | None = None
    every_job: bool = False
    rereads: bool = False


class _LostError(Exception):
    """The job or what it needs changed between the display and the write.

    Attributes:
        message: The closed line to print.
        reason: The closed word of the audit row.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


# --- writing: one transaction, one audit row ------------------------------------------------------


async def _record(
    request: QueueRequest,
    job_id: int | None,
    now: str,
    *,
    reason: str | None,
    refused: bool,
    joined: bool,
) -> None:
    """Write one audit row: the job id and a closed word, never a name, a title or a text."""
    await record_admin_operation(
        actor_label=request.actor_label,
        actor_role=AdminActorRole.BUILDER,
        operation=_OPERATIONS[request.action],
        target_kind=TargetKind.DOCUMENT,
        field_id=None if job_id is None else f"job:{job_id}",
        target_entity_id=None,
        outcome=AdminOutcomeStatus.REFUSED if refused else AdminOutcomeStatus.APPLIED,
        reason=reason,
        recorded_at=now,
        manage_transaction=not joined,
    )


async def _refuse(
    request: QueueRequest,
    job_id: int | None,
    now: str,
    write_text: WriteText,
    message: str,
    why: str,
) -> int:
    """Print a refusal and audit it; return ``1``.

    When the database is locked the audit row cannot be written either (the lock that refused the
    write refuses it too): nothing is invented, and one closed log line says what was refused.
    """
    write_text(message)
    try:
        await _record(request, job_id, now, reason=why, refused=True, joined=False)
    except sqlite3.OperationalError:
        logger.warning("event=document.review outcome=refused reason=%s", why)
    return 1


async def _attempt(
    request: QueueRequest,
    job_id: int | None,
    now: str,
    write_text: WriteText,
    action: Callable[[AuditHook], Awaitable[None]],
    *,
    note: str,
    refused: bool = False,
) -> bool:
    """Run one write whose transaction also writes the audit row; say and audit why it failed.

    Args:
        request: The invocation (its actor and action make the audit row).
        job_id: The job the audit row names, or ``None`` for a batch.
        now: The instant of the audit row.
        write_text: Prints one line.
        action: The write; it must call the hook it is given inside its transaction.
        note: The closed word of the audit row the write itself leaves.
        refused: Whether that row says ``refused`` (a job the review ended) and not ``applied``.

    Returns:
        Whether the write was made.
    """
    audit = partial(_audit_hook, request, job_id, now, note, refused)
    try:
        await action(audit)
    except _LostError as lost:
        await _refuse(request, job_id, now, write_text, lost.message, lost.reason)
    except JobStoringError:  # the server claimed the job to store it: a cancel would lose
        await _refuse(request, job_id, now, write_text, _STORING, "storing")
    except JobMovedError:  # a lost race: cancelled, expired, read again, approved elsewhere
        await _refuse(request, job_id, now, write_text, _CHANGED, "changed")
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorname != _BUSY:
            raise
        await _refuse(request, job_id, now, write_text, _LOCKED, "locked")
    else:
        return True
    return False


async def _audit_hook(
    request: QueueRequest,
    job_id: int | None,
    now: str,
    note: str,
    refused: bool,
    _conn: aiosqlite.Connection,
) -> None:
    """The ``AuditHook`` of a write: its audit row, in the write's own transaction."""
    await _record(request, job_id, now, reason=note, refused=refused, joined=True)


# --- the listings: no PIN, counts only ------------------------------------------------------------


def _span(seconds: float) -> str:
    """A length of time in the largest unit that fits: «5 min», «2 h 10 min», «3 d»."""
    minutes = int(seconds // _SECONDS_IN_MINUTE)
    hours, minutes_left = divmod(minutes, _MINUTES_IN_HOUR)
    days = hours // _HOURS_IN_DAY
    if days:
        return f"{days} d"
    if hours:
        return f"{hours} h {minutes_left} min"
    return f"{minutes} min" if minutes else "menos de 1 min"


def _estimate(job: DocumentJob, elapsed: float) -> str:
    """The time left of a light job being read: ``elapsed * (total - done) / done``, else none.

    The heavy lane has none: it waits for the night, so the time since it was queued says nothing
    about its speed (and no column keeps when reading began).
    """
    if job.lane is Lane.HEAVY and job.state in {JobState.QUEUED, JobState.READING}:
        if job.read_now:  # the owner asked for it: it is read outside the window, not at night
            return _NOW_READING if job.state is JobState.READING else _NOW_QUEUED
        return _NIGHT_WAIT if job.units_done <= 0 else _NIGHT_READ
    if (
        job.state is not JobState.READING
        or job.units_done <= 0
        or job.units_total <= job.units_done
    ):
        return _NO_ESTIMATE
    return f"faltan unos {_span(elapsed * (job.units_total - job.units_done) / job.units_done)}"


def _queue_line(job: DocumentJob, moment: datetime) -> str:
    """One live job as ids, states and counts: never a file name, a title or a text."""
    elapsed = 0.0 if job.created_at is None else (moment - job.created_at).total_seconds()
    parts = [
        f"[{job.id}] {_STATES[job.state]}",
        f"carril {_LANES[job.lane]}",
        f"formato {job.format}",
        f"{job.units_done}/{job.units_total} unidades",
        f"transcurrido {_span(max(elapsed, 0.0))}",
        _estimate(job, elapsed),
    ]
    if job.replaces_source_id is not None:
        parts.append(f"re-lectura de [{job.replaces_source_id}]")
    if job.read_now:
        parts.append("marcado para ahora")
    return "  " + ", ".join(parts)


async def _without_original(write_text: WriteText) -> None:
    """List the stored sources an older reader read and whose file was never kept (Task 10, D-24).

    Ids and the count only, never a title: this listing asks for no PIN.
    """
    missing = (await plan_rereads()).without_original
    if not missing:
        return
    write_text(
        f"Sin original: {len(missing)} (el mismo archivo, en la carpeta de entrada, se vuelve a leer)."
    )
    for source_id in missing[:_NO_ORIGINAL_SHOWN]:
        write_text(f"  [{source_id}] {_NO_ORIGINAL}")
    if len(missing) > _NO_ORIGINAL_SHOWN:
        write_text(f"  y {len(missing) - _NO_ORIGINAL_SHOWN} más.")


async def _queue(write_text: WriteText, now: str) -> int:
    """List every live job, the jobs that ended with a reason lately, and the files nothing reads."""
    moment = parse_instant(now)
    jobs = await live_jobs()
    write_text("Cola de documentos:" if jobs else "No hay documentos en la cola.")
    for job in jobs:
        write_text(_queue_line(job, moment))
    if jobs:
        write_text(_ESTIMATE_RULE)
    days = settings.document_queue_ended_days
    ended = await recent_ended(instant_text(moment - timedelta(days=days)))
    if ended:
        write_text(f"Terminaron sin guardarse (últimos {days} días):")
    for job in ended:
        write_text(f"  [{job.id}] {_STATES[job.state]}: {job.refusal_reason}")
    ignored = await ignored_in_inbox()
    if ignored.unsupported or ignored.too_big:
        write_text(
            f"En la carpeta de entrada hay archivos que nadie leerá: {ignored.unsupported} de "
            f"un formato que no se admite y {ignored.too_big} demasiado grandes."
        )
    await _without_original(write_text)
    return 0


async def _pending(write_text: WriteText) -> int:
    """List the read jobs waiting for a review: counts only, re-reads marked as such."""
    waiting = [job for job in await live_jobs() if job.state is JobState.READ]
    if not waiting:
        write_text("No hay trabajos esperando revisión.")
        return 0
    write_text("Esperan revisión:")
    for job in waiting:
        mark = (
            "" if job.replaces_source_id is None else f", re-lectura de [{job.replaces_source_id}]"
        )
        write_text(
            f"  [{job.id}] formato {job.format}, {job.units_total} unidades, "
            f"nivel sugerido {job.suggested_level}{mark}"
        )
    write_text("Revisa uno con `docs review <número>`, o todos con `--all` o `--rereads`.")
    return 0


async def _approve_row(
    conn: aiosqlite.Connection, owner: int, job: DocumentJob, a: Answers
) -> None:
    """Approve one job inside the open transaction, checking everything again (T4, T5, T6).

    Raises:
        _LostError: If the source it replaces is gone, its title is held by another document, or
            another approved job already replaces the same source.
        JobMovedError: If the job is no longer the one that was shown (``approve``'s compare-and-set).
    """
    stored = await sources_of(owner_entity_id=owner)  # the one connection: inside the transaction
    if a.replaces is not None and all(s.id != a.replaces for s in stored):
        raise _LostError(SOURCE_GONE, "source")
    live = await live_jobs()
    if a.replaces is not None and any(
        other.state is JobState.APPROVED
        and other.replaces_source_id == a.replaces
        and other.id != job.id
        for other in live
    ):
        raise _LostError(OTHER_REREAD, "reread")
    if fold(a.title) in taken_titles(stored, live, keep=a.replaces, job_id=job.id):
        raise _LostError(_TITLE_TAKEN_NOW, "title")
    approval = JobApproval(
        title=a.title, level=a.level, document_date=a.day, replaces_source_id=a.replaces
    )
    await approve(conn, job.id, approval, expect=ExpectedJob(job.file_sha256, job.units_done))


async def _read_job(job_id: int | None) -> DocumentJob | None:
    """The live job with this id that is ``read``, or ``None``."""
    return next((j for j in await live_jobs() if j.id == job_id and j.state is JobState.READ), None)


async def _refuse_job(
    request: QueueRequest, job: DocumentJob, reason: str, now: str, write_text: WriteText
) -> int:
    """End a job whose text cannot be stored (D-22, T8): the reason is shown, never the text."""
    closed = closed_reason(reason)
    write_text(closed)

    async def action(audit: AuditHook) -> None:
        await finish(job.id, JobState.REFUSED, reason=closed, audit=audit, checkpoint=False)

    why = "secret" if closed == HOLDS_A_CODE else "text"
    await _attempt(request, job.id, now, write_text, action, note=why, refused=True)
    return 1


async def _review_one(
    request: QueueRequest,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    confirm: Confirm,
) -> int:
    """Review one read job under the PIN already verified, and approve it after ``SI``."""
    job = await _read_job(request.job_id)
    if job is None:
        return await _refuse(request, request.job_id, now, write_text, _NOT_READ, "state")
    try:
        reviewed = await read_back(job)
    except DocumentRefusedError as exc:
        return await _refuse_job(request, job, exc.reason, now, write_text)
    stored = await sources_of(owner_entity_id=owner)
    reread = job.replaces_source_id is not None
    if reread and all(source.id != job.replaces_source_id for source in stored):
        # T6: a re-read replaces the owner's own stored source, or nothing.
        return await _refuse(request, job.id, now, write_text, SOURCE_GONE, "source")
    near = (
        None
        if reread or not stored
        else closest_source(
            shingles([s.body for s in reviewed.sections]), await stored_shingles(owner)
        )
    )
    show(reviewed, near, reread=reread, write_text=write_text)
    return await _ask_and_approve(
        request,
        owner,
        _Shown(reviewed, stored, near),
        _Console(read_text, write_text, now, confirm),
    )


@dataclass(frozen=True)
class _Shown:
    """What the owner was just shown for one job: the job read back, their sources, the near one."""

    reviewed: Reviewed
    stored: list[DocumentSource]
    near: NearDuplicate | None


@dataclass(frozen=True)
class _Console:
    """The owner's terminal for one run: its two ends, the audit instant and the ``SI`` question."""

    read_text: ReadText
    write_text: WriteText
    now: str
    confirm: Confirm


async def _ask_and_approve(
    request: QueueRequest, owner: int, shown: _Shown, console: _Console
) -> int:
    """Ask what the job becomes, confirm with ``SI`` and write the approval (T4, T5, T6)."""
    write_text, now, confirm = console.write_text, console.now, console.confirm
    job = shown.reviewed.job
    try:
        answers = decide(
            shown.reviewed,
            shown.stored,
            await live_jobs(),
            shown.near,
            console.read_text,
            write_text,
        )
    except AbandonedError:
        write_text(_GIVE_UP)
        return 1
    day = "sin fecha" if answers.day is None else spanish_date(answers.day)
    write_text(
        f"Se aprobará [{job.id}] «{printable(answers.title, MAX_TITLE)}», nivel {answers.level}, "
        f"{day}."
    )
    if not confirm():
        return 1

    async def action(audit: AuditHook) -> None:
        async with db.transaction() as conn:
            await _approve_row(conn, owner, job, answers)
            await audit(conn)

    if not await _attempt(request, job.id, now, write_text, action, note=answer_note(answers)):
        return 1
    write_text("Aprobado. El servidor lo guarda en su próximo momento libre.")
    return 0


async def _review_batch(
    request: QueueRequest, owner: int, write_text: WriteText, now: str, confirm: Confirm
) -> int:
    """Show one table of the read jobs (or of the re-reads) and approve them with one ``SI``."""
    read = [job for job in await live_jobs() if job.state is JobState.READ]
    rereads = [job for job in read if job.replaces_source_id is not None]
    pool = rereads if request.rereads else [job for job in read if job not in rereads]
    if not pool:
        write_text("No hay trabajos esperando revisión de ese tipo.")
        return 0
    stored = await sources_of(owner_entity_id=owner)
    rows, left_out = await plan_batch(pool, stored, await live_jobs(), owner)
    for row in rows:
        write_text(row_line(row, stored))
    for job_id, why in left_out:
        write_text(f"  Fuera del lote [{job_id}]: {why}. Revísalo con `docs review {job_id}`.")
    if not request.rereads and rereads:
        write_text(f"Hay {len(rereads)} re-lecturas: se aprueban con `docs review --rereads`.")
    if not rows:
        return 0
    write_text(f"Se aprobarán {len(rows)} trabajos.")
    if not confirm():
        return 1
    return await _approve_batch(request, owner, rows, now, write_text)


async def _approve_batch(
    request: QueueRequest, owner: int, rows: list[Row], now: str, write_text: WriteText
) -> int:
    """Approve every row in one transaction, each one checked on its own (compare-and-set)."""
    lost: list[tuple[int, str]] = []

    async def action(_audit: AuditHook) -> None:
        async with db.transaction() as conn:
            for row in rows:
                try:
                    await _approve_row(conn, owner, row.job, row.answers)
                except _LostError as bad:
                    lost.append((row.job.id, bad.message))
                    await _record(
                        request, row.job.id, now, reason=bad.reason, refused=True, joined=True
                    )
                except JobMovedError:
                    lost.append((row.job.id, _CHANGED))
                    await _record(
                        request, row.job.id, now, reason="changed", refused=True, joined=True
                    )
                else:
                    await _record(
                        request,
                        row.job.id,
                        now,
                        reason=answer_note(row.answers),
                        refused=False,
                        joined=True,
                    )

    if not await _attempt(request, None, now, write_text, action, note="batch"):
        return 1
    for job_id, message in lost:
        write_text(f"  [{job_id}] {message}")
    if len(rows) > len(lost):
        write_text(
            f"Aprobados {len(rows) - len(lost)} trabajos. "
            "El servidor los guarda en su momento libre."
        )
    return 1 if lost else 0


# --- cancel and «now» -----------------------------------------------------------------------------


async def _live_job(job_id: int | None) -> DocumentJob | None:
    return next((j for j in await live_jobs() if j.id == job_id), None)


async def _cancel(request: QueueRequest, write_text: WriteText, now: str, confirm: Confirm) -> int:
    """Cancel a live job: its row ends and its text goes; the server deletes its folder."""
    job = await _live_job(request.job_id)
    if job is None:
        return await _refuse(request, request.job_id, now, write_text, _NOT_LIVE, "state")
    write_text(
        f"Se cancela [{job.id}] {printable(job.file_name or '', NAME_CHARS)} ({_STATES[job.state]})."
    )
    if not confirm():
        return 1

    async def action(audit: AuditHook) -> None:
        await finish(job.id, JobState.CANCELLED, audit=audit, checkpoint=False)

    if not await _attempt(request, job.id, now, write_text, action, note="cancelled"):
        return 1
    write_text("Cancelado. El servidor borra su carpeta en su próximo ciclo.")
    return 0


async def _mark_now(
    request: QueueRequest, write_text: WriteText, now: str, confirm: Confirm
) -> int:
    """Mark a queued or reading job «read now»: the heavy lane reads it outside its window."""
    job = await _live_job(request.now_job)
    if job is None or job.state not in {JobState.QUEUED, JobState.READING}:
        return await _refuse(request, request.now_job, now, write_text, _NOT_WAITING, "state")
    write_text(
        f"Se lee ahora [{job.id}] (carril {_LANES[job.lane]}), aunque no sea la hora de la noche."
    )
    if not confirm():
        return 1

    async def action(audit: AuditHook) -> None:
        async with db.transaction() as conn:
            await mark_now(conn, job.id)
            await audit(conn)

    if not await _attempt(request, job.id, now, write_text, action, note="now"):
        return 1
    write_text("Marcado. El servidor lo lee en su próximo ciclo libre.")
    return 0


# --- the entry point ------------------------------------------------------------------------------


async def run_queue(
    request: QueueRequest,
    *,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    verify_pin: VerifyPin,
    confirm: Confirm,
) -> int:
    """Run one queue action while the server runs.

    Args:
        request: The action and its arguments.
        owner: The ready owner's entity id.
        read_text: Prompts for and returns one visible line.
        write_text: Prints one line (this terminal only).
        now: UTC ISO 8601 with microseconds (32 characters), shared by the audit rows.
        verify_pin: Asks and verifies the owner's PIN (``queue`` and ``pending`` need none).
        confirm: Asks ``SI`` (honours ``--dry-run``).

    Returns:
        ``0`` on success, ``1`` on a refusal, a lost race or a cancelled action.
    """
    if request.action == "pending":
        return await _pending(write_text)
    if request.action == "queue" and request.now_job is None:
        return await _queue(write_text, now)
    try:
        validated_label(request.actor_label)  # before the PIN: a bad label is refused unasked
    except ValueError:
        write_text(_BAD_LABEL)
        return 1
    one_job = not (request.every_job or request.rereads)
    if request.action == "review" and one_job and request.job_id is None:
        write_text(_NEEDS_JOB)  # before the PIN: a missing number costs no attempt
        return 1
    if not await verify_pin():
        job_id = request.now_job if request.action == "queue" else request.job_id
        return await _refuse(request, job_id, now, write_text, NO_PIN, "pin")
    return await _with_pin(request, owner, read_text, write_text, now, confirm)


async def _with_pin(
    request: QueueRequest,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    confirm: Confirm,
) -> int:
    """Route the action that needs the owner's PIN (already verified)."""
    if request.action == "cancel":
        return await _cancel(request, write_text, now, confirm)
    if request.action == "queue":
        return await _mark_now(request, write_text, now, confirm)
    if request.every_job or request.rereads:
        return await _review_batch(request, owner, write_text, now, confirm)
    return await _review_one(request, owner, read_text, write_text, now, confirm)
