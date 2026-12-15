"""The document queue's store: an approved job becomes a source and its original is kept.

Plan 0093 Task 8 (D-1, D-6, D-12, D-14, D-24, D-33; ADR 0034, ADR 0038 decision 4, ADR 0042). The
loop (``document_queue``) decides *when* (an idle tick, one job at a time, parks and retries); this
module does the work and says what it came to through the small ``Host`` the loop lends it, so it
needs neither the loop's memory nor its log.

The owner's review only records an approval (title, level, date, maybe the source it replaces); the
server stores it here, with ``docs add``'s own writer (``insert_source``: sections cut from the
staged units, the dropped-section rule, the current ``pipeline_version``, the document date and one
audit row that holds the source and job ids only). The order is:

1. The original is looked at again (``check_original`` with nothing remembered: bytes that changed
   after the review store nothing and refuse the job) and the idle gate is asked once more, because
   hashing a big file takes a while.
2. The job is claimed (``claim_for_store``, a short transaction): from here the owner's cancel is
   refused, so it cannot lose a race against what follows.
3. The source and its audit row in one transaction (which still checks the job is ``approved``).
4. The file moves to ``originals/<sha256><suffix>`` (``document_originals``).
5. The replaced source, if any, is deleted through the deletion register; once that commits, the
   register unlinks the replaced source's original unless a stored source (the same bytes of a
   re-read) or a live job still holds it (Task 9).
6. The job's folder goes (a folder that cannot be deleted is the worker's tidy-up to retry, not a
   reason to leave the job open) and the job ends ``stored``: its staged text erased, the log
   checkpointed.

A re-read keeps the bytes of its old source, and one owner cannot hold two sources of the same
bytes, so for a re-read steps 3 and 5 are one: the register line is written first and the old row
is deleted and the new one inserted in the same transaction. A new version (other bytes) is stored
first and its predecessor forgotten afterwards (D-33). A replacement never weakens the level of
what it replaces. The deletion of a source ends the live jobs that would store it again (migration
026's trigger) but never the claimed job that has stored nothing, which is the one doing the
replacement; and once the register line is on disk the job stays claimed and is retried whatever
fails next (``ReplacementPendingError`` for a refusal in that window), because a cancel or a refusal
then would lose the old version with nothing in its place. The lifespan replays the register
*before* the repair clears the claims, which is what keeps that job alive after a crash.

Every step is safe to repeat, so a crash at any point is repaired by ``repair_stored``, the loop's
first act after a start (the lifespan has replayed the register by then). It clears the claims a
crash left, sweeps the half copies in ``originals/``, and finishes an approved job whose source
already exists *and was written by that job* (the job's own row names it); one without a source
simply waits for its tick. A source with the job's bytes that the job did not write (a ``docs add``
of the same file, another job) is not the job's: the job is refused as a duplicate and nothing is
deleted. Approved jobs also wait while the queue is switched off (``DOCUMENT_QUEUE_ENABLED``, off
by default): nothing stores, repairs or erases them until the queue runs again, and its first act is
that repair. So a claim a crash left also stays until then, and the owner's cancel of that one job
is refused («ya se está guardando») while the queue is off; the repair clears the claim when it runs.

Our failures (a full disk, a link where a folder should be, other bytes under a kept name, a
refusal of the database) are raised to the loop, which logs them by type, retries and parks the job
as it does a reading's; only a problem of the file refuses a job. The server never opens the
original to parse it: it looks, hashes, links and deletes (the child alone opens it, ADR 0042), so
no parser is imported here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import time
from typing import TYPE_CHECKING, Final, Protocol

from server import db
from server.memory import document_originals as originals
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    record_admin_operation,
)
from server.memory.deletion_register import Deletion, DeletionKind, forget
from server.memory.document_gate import DocumentRefusedError
from server.memory.document_index import FitPreemptedError, fit_sections
from server.memory.document_jobs import (
    DUPLICATE,
    SOURCE_GONE,
    DocumentJob,
    JobState,
    approved_jobs,
    claim_for_store,
    extracted_from_units,
    finish,
    now_utc,
    record_stored_source,
    release_store_claims,
    require_approved,
    staged_units,
    stored_source_id,
)
from server.memory.document_queue_files import (
    QUEUE_DIR,
    Original,
    OriginalRefusedError,
    check_original,
)
from server.memory.document_report import prepare_document
from server.memory.document_reread import sweep_copies
from server.memory.document_store import (
    DocumentExistsError,
    NewSection,
    NewSource,
    insert_source,
    source_id_of,
    sources_of,
    stricter,
)
from server.memory.document_titles import DEFAULT_TITLE, MAX_TITLE, printable
from server.memory.owner_credentials import get_ready_owner
from server.settings import settings
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path

    import aiosqlite
    import httpx

    from server.memory.document_store import DocumentSource

__all__ = ["Host", "ReplacementPendingError", "repair_stored", "store_checked"]

logger = logging.getLogger(__name__)

#: The audit row's actor: the server's own worker, acting on the owner's approval.
_ACTOR: Final = "document_queue"
_AUDIT_JOB: Final = "job:{job_id}"
_AUDIT_DROPPED: Final = ";dropped_sections:{count}"
_CHANNEL: Final = "admin_local"


class ReplacementPendingError(Exception):
    """A re-read's register line is on disk but its store did not finish: the job stays claimed.

    The line will be applied by the next ``forget`` or ``replay_register`` and deletes the old
    source, so refusing the job now, or letting the owner cancel it, would lose both versions. The
    loop treats it as any failure of ours: it logs the type and retries the job (``__cause__`` says
    what failed).
    """


class Host(Protocol):
    """What the loop lends the store: its gate, its log lines, its refusal and its folder delete."""

    def is_idle(self, now: datetime) -> bool:
        """Whether nobody is talking to the robot at *now*."""
        ...

    def stored(self, job: DocumentJob, started: float, *, repaired: bool = False) -> None:
        """Log that *job* ended ``stored`` (``repaired``: a crash had left it half done)."""
        ...

    def original_lost(self, job: DocumentJob) -> None:
        """Log that *job* was stored but its original could not be kept (a warning)."""
        ...

    def failed(self, job: DocumentJob | None, error: str) -> None:
        """Log a failure of ours that the next tick repeats; *error* is a type name, never text."""
        ...

    async def refuse(self, job: DocumentJob, reason: str, started: float) -> None:
        """End *job* as refused with a closed *reason* and delete its folder."""
        ...

    async def delete_folder(self, job_id: int, state: JobState) -> bool:
        """Delete the job's folder with the safe delete; whether it is gone."""
        ...

    def forget_job(self, job_id: int) -> None:
        """Drop what the loop remembers for a job that ended."""
        ...


@dataclass(frozen=True)
class _Prepared:
    """What the staged units become: the sections to insert and how many the secret rule dropped."""

    sections: list[NewSection]
    dropped: int


async def _prepare(
    job: DocumentJob, title: str, client: httpx.AsyncClient, idle: Callable[[], bool]
) -> _Prepared:
    """Cut the job's staged units into the sections to store, the way ``docs add`` cuts a file.

    Ollama may be down: ``fit_sections`` then leaves the sections as cut and the conversation job
    gives them their vectors later, as it does for ``docs add``. *idle* is asked before every
    embedding, so a turn that begins stops the fitting (nothing is written yet).

    Raises:
        DocumentRefusedError: With the closed reason of ``prepare_document`` or of the fit.
        FitPreemptedError: If a turn began while the sections were being fitted.
    """
    text = extracted_from_units(job.format, await staged_units(job.id))
    sections, report = await asyncio.to_thread(prepare_document, text, started_at=time.monotonic())
    fitted = await fit_sections(client, sections, title=title, stored_format=job.format, idle=idle)
    return _Prepared(fitted, report.sections_dropped)


async def _audit(
    operation: AdminOperationKind, source_id: int, job_id: int, at: str, *, dropped: int = 0
) -> None:
    """Write one audit row in the open transaction: the source id and the job id, never a title."""
    reason = _AUDIT_JOB.format(job_id=job_id)
    if dropped:
        reason += _AUDIT_DROPPED.format(count=dropped)
    await record_admin_operation(
        actor_label=_ACTOR,
        actor_role=AdminActorRole.BUILDER,
        operation=operation,
        target_kind=TargetKind.DOCUMENT,
        field_id=str(source_id),
        target_entity_id=None,
        outcome=AdminOutcomeStatus.APPLIED,
        reason=reason,
        recorded_at=at,
        manage_transaction=False,
    )


async def _stored_by(job_id: int, source_id: int) -> bool:
    """Whether this job wrote the source: the job's own row names it.

    The id is recorded in the transaction that writes the source, so after a crash the two exist
    together. A source with the same bytes that the job does not name is somebody else's.
    """
    return await stored_source_id(job_id) == source_id


async def _write_source(
    conn: aiosqlite.Connection, job: DocumentJob, source: NewSource, prepared: _Prepared, at: str
) -> int:
    """Store the source, its sections and its audit row; the job must still be ``approved``."""
    await require_approved(conn, job.id)
    source_id = await insert_source(conn, source=source, sections=prepared.sections)
    await record_stored_source(conn, job.id, source_id)
    await _audit(AdminOperationKind.ADD, source_id, job.id, at, dropped=prepared.dropped)
    return source_id


async def _replace_in_one_step(
    job: DocumentJob,
    source: NewSource,
    prepared: _Prepared,
    old: int,
    now: datetime,
    on_durable: Callable[[], None],
) -> int:
    """Delete the old source and store the new one in the register's own transaction.

    The register line is written before anything changes (a crash leaves the old one deleted at the
    replay and the job to be stored again); the job is claimed by then, so the owner's cancel
    cannot land between that line and the new source, and the deletion's trigger leaves a claimed
    job that stored nothing alone. *on_durable* is called when the line is on disk.
    """
    at = instant_text(now)
    stored: list[int] = []

    async def write(conn: aiosqlite.Connection) -> None:
        stored.append(await _write_source(conn, job, source, prepared, at))
        await _audit(AdminOperationKind.DELETE, old, job.id, at)

    await forget(
        [Deletion(DeletionKind.DOCUMENT, old)], now=now, audit=write, on_durable=on_durable
    )
    return stored[0]


async def _insert(
    job: DocumentJob,
    source: NewSource,
    prepared: _Prepared,
    now: datetime,
    *,
    replacing_same_bytes: int | None,
    on_durable: Callable[[], None],
) -> int:
    """Store the source: in its own transaction, or in the deletion of the source it re-reads."""
    if replacing_same_bytes is not None:
        return await _replace_in_one_step(
            job, source, prepared, replacing_same_bytes, now, on_durable
        )
    async with db.transaction() as conn:
        return await _write_source(conn, job, source, prepared, instant_text(now))


async def _kept_from_queue(root: Path, job: DocumentJob, checked: Original | None) -> bool:
    """Move the job's queued file into ``originals/``; whether it was kept.

    Args:
        root: ``DOCUMENTS_DIR``.
        job: The job being stored.
        checked: The file ``check_original`` saw a moment ago, or ``None`` to look at it again (a
            repair after a crash).

    Returns:
        ``False`` when the file is gone or is not the one that was stored: nothing to keep.

    Raises:
        OSError: A failure of ours (a full disk, a link where the folder should be, other bytes
            under the name): the caller retries.
    """
    try:
        if checked is None:
            checked = await asyncio.to_thread(check_original, root, job, None)
        await asyncio.to_thread(originals.keep_from_queue, root, checked, job.file_sha256)
    except (OriginalRefusedError, originals.OriginalChangedError):
        # A move cut between the link and the removal leaves the file under two names, which
        # neither check accepts: finish it instead of calling the original lost.
        queue_folder = root / QUEUE_DIR / str(job.id)
        return await asyncio.to_thread(
            originals.complete_interrupted_move, root, queue_folder, job.file_sha256
        )
    return True


async def _keep_original(host: Host, job: DocumentJob, checked: Original | None) -> None:
    """Keep the job's original under ``originals/``; say so if there is none to be found."""
    root = settings.documents_dir
    if await _kept_from_queue(root, job, checked):
        return
    if await asyncio.to_thread(originals.find_kept, root, job.file_sha256) is None:
        host.original_lost(job)


async def _delete_replaced(job: DocumentJob, owner: int, new_id: int, now: datetime) -> None:
    """Delete the source this job replaces through the register, if it is still there."""
    old = job.replaces_source_id
    if old is None or old == new_id:
        return
    if all(source.id != old for source in await sources_of(owner_entity_id=owner)):
        return

    async def audit(_conn: aiosqlite.Connection) -> None:
        await _audit(AdminOperationKind.DELETE, old, job.id, instant_text(now))

    await forget([Deletion(DeletionKind.DOCUMENT, old)], now=now, audit=audit)


async def _complete(
    host: Host,
    job: DocumentJob,
    owner: int,
    source_id: int,
    now: datetime,
    checked: Original | None,
) -> None:
    """Do what is left after a source is stored: its original, the replaced source, the end.

    Every step can be repeated, so a crash anywhere is finished by running this again. A folder
    that cannot be deleted does not keep the job open (its staged text must go): the worker's
    tidy-up deletes the folder of an ended job later.
    """
    await claim_for_store(job.id)  # a repair after a restart cleared the claim; a cancel must wait
    await _keep_original(host, job, checked)
    await _delete_replaced(job, owner, source_id, now)
    await host.delete_folder(job.id, JobState.STORED)
    await finish(job.id, JobState.STORED)
    host.forget_job(job.id)


def _new_source(
    job: DocumentJob, owner: int, replaced: DocumentSource | None, now: datetime
) -> NewSource:
    """The source an approved job becomes (the approval's title, level and date).

    A re-read that was approved with no date keeps the date of the source it replaces (the owner
    typed none, so the stored one stands); a date the owner typed wins.
    """
    approved = job.level or job.suggested_level
    day = (
        job.document_date
        if job.document_date is not None or replaced is None
        else replaced.document_date
    )
    return NewSource(
        owner_entity_id=owner,
        title=printable(job.title or "", MAX_TITLE) or DEFAULT_TITLE,
        file_sha256=job.file_sha256,
        format=job.format,
        level=approved if replaced is None else stricter(approved, replaced.level),
        channel=_CHANNEL,
        loaded_at=instant_text(now),
        loaded_by_entity_id=owner,
        document_date=day,
    )


async def _replaced_by(job: DocumentJob, owner: int) -> DocumentSource | None:
    """The owner's source this job replaces; ``None`` when it replaces nothing.

    Raises:
        DocumentRefusedError: With ``SOURCE_GONE`` if the source is not the owner's any more.
    """
    if job.replaces_source_id is None:
        return None
    for source in await sources_of(owner_entity_id=owner):
        if source.id == job.replaces_source_id:
            return source
    raise DocumentRefusedError(SOURCE_GONE)


async def _write(
    job: DocumentJob,
    owner: int,
    now: datetime,
    client: httpx.AsyncClient,
    existing: int | None,
    idle: Callable[[], bool],
) -> int:
    """Cut the text, claim the job and write the source; release the claim if nothing was decided.

    The claim is released when the failure came before the re-read's register line was on disk. From
    then on the old source is promised to the register, so the job stays claimed and is retried: a
    cancel or a refusal now would lose the old version with nothing in its place.

    Raises:
        DocumentRefusedError: With the closed reason of the text or of the replaced source.
        DocumentExistsError: If the owner already holds a source with these bytes.
        FitPreemptedError: If a turn began before the claim (nothing was claimed or written).
        ReplacementPendingError: If the line was on disk and the write then failed with a refusal.
        Exception: A failure of ours; the claim is released first unless the line was on disk.
    """
    source = _new_source(job, owner, await _replaced_by(job, owner), now)
    prepared = await _prepare(job, source.title, client, idle)
    await claim_for_store(job.id)
    promised = False

    def line_is_durable() -> None:
        nonlocal promised
        promised = True

    try:
        return await _insert(
            job, source, prepared, now, replacing_same_bytes=existing, on_durable=line_is_durable
        )
    except (DocumentRefusedError, DocumentExistsError) as refusal:
        if promised:  # the job is not refused while the old source is owed to the register
            raise ReplacementPendingError("the old source is promised to the register") from refusal
        await release_store_claims(job.id)  # nothing was stored: the owner may cancel again
        raise
    except Exception:
        if not promised:
            await release_store_claims(job.id)
        raise


async def store_checked(
    host: Host,
    job: DocumentJob,
    owner: int,
    now: datetime,
    started: float,
    client: httpx.AsyncClient,
) -> None:
    """Store one approved job: look at its file, cut its text, write the source, finish the rest.

    Args:
        host: The loop, for its gate, its log, its refusals and its folder delete.
        job: The approved job.
        owner: The ready owner's entity id.
        now: The tick's instant.
        started: ``time.perf_counter()`` when the step began, for the log line.
        client: The lifespan's shared HTTP client, which ``fit_sections`` asks Ollama through.

    Raises:
        Exception: A failure of ours (the loop logs it by type, retries and parks the job); a
            problem of the file or the text ends the job as refused instead.
    """
    existing = await source_id_of(owner_entity_id=owner, file_sha256=job.file_sha256)
    if existing is not None and existing != job.replaces_source_id:
        if not await _stored_by(job.id, existing):  # somebody else's source holds these bytes
            await host.refuse(job, DUPLICATE, started)
            return
        await _complete(host, job, owner, existing, now, None)  # a crash left it stored
        host.stored(job, started)
        return
    try:
        checked = await asyncio.to_thread(check_original, settings.documents_dir, job, None)
    except OriginalRefusedError as refused:  # the bytes are not the ones the owner approved
        await host.refuse(job, refused.reason, started)
        return
    if not host.is_idle(now):  # a turn began while a big file was hashed
        return
    try:
        source_id = await _write(job, owner, now, client, existing, lambda: host.is_idle(now))
    except FitPreemptedError:  # a turn began while the sections were fitted: the next idle tick
        return
    except (DocumentRefusedError, DocumentExistsError) as refused:
        reason = refused.reason if isinstance(refused, DocumentRefusedError) else DUPLICATE
        await host.refuse(job, reason, started)
        return
    await _complete(host, job, owner, source_id, now, checked)
    host.stored(job, started)


async def _sweep(host: Host) -> None:
    """Delete the copies a crash left in ``originals/`` and (a re-read's) in ``queue/``.

    A failure is logged by its type.
    """
    try:
        await asyncio.to_thread(originals.sweep_temporaries, settings.documents_dir)
    except OSError as exc:  # a link where the folder should be: the store reports it when it runs
        host.failed(None, type(exc).__name__)
    try:
        await sweep_copies()
    except OSError as exc:
        host.failed(None, type(exc).__name__)


async def repair_stored(host: Host) -> int:
    """Clean up after a crash: clear claims, sweep half copies, finish what a job left half done.

    Run once, first thing after a start (the register has been replayed by then). A job whose own
    source exists gets what is left: its original kept, its replaced source deleted, its folder
    and staged text erased. A job without a source is left for its tick, which also refuses one
    whose bytes another source holds. An error is logged by its type and the next job goes on (the
    tick repeats the steps).

    Args:
        host: The loop, for its log and its folder delete.

    Returns:
        How many jobs ended.
    """
    await release_store_claims()
    await _sweep(host)
    jobs = await approved_jobs()
    owner = await get_ready_owner() if jobs else None
    if owner is None:
        return 0
    repaired = 0
    for job in jobs:
        existing = await source_id_of(owner_entity_id=owner, file_sha256=job.file_sha256)
        if existing is None or existing == job.replaces_source_id:
            continue  # nothing stored (or the old source of a re-read): the tick stores it
        if not await _stored_by(job.id, existing):
            continue  # not this job's: the tick refuses it as a duplicate
        started = time.perf_counter()
        try:
            await _complete(host, job, owner, existing, now_utc(), None)
        except Exception as exc:  # the tick repeats what failed; one job must not stop the rest
            host.failed(job, type(exc).__name__)
            continue
        repaired += 1
        host.stored(job, started, repaired=True)
    return repaired
