"""The document loading queue's worker: two lanes, a night window, batches that a turn cuts short.

One background task inside the running server (Plan 0093 Task 5, ADR 0043 decision 8). Every
``DOCUMENT_QUEUE_POLL_S`` (``DOCUMENT_QUEUE_PAUSE_S`` after a batch) it runs one tick:

1. Only while nobody is talking to the robot: no request in flight, the quiet period over (the
   shared idle gate) and no open conversation record (the same rule the diary follows). The gate is
   asked again after the original has been checked, because hashing a big file takes a while.
2. The inbox: ``document_inbox.intake_once`` takes at most one stable file. An error there is logged
   by its type and the tick goes on.
3. The tidy-up of the owner's side of the queue (Plan 0093 Task 7): a job read and not reviewed
   for ``DOCUMENT_QUEUE_REVIEW_DAYS`` is cancelled (counted from when it reached ``read``: nothing
   touches the row of a read job, so its ``updated_at`` is that time), and the folder of every
   cancelled or refused job that still has one is deleted with the safe delete: ``iroko-admin``
   only writes the job's row and never touches ``queue/``.
4. The store of the owner's approvals (Plan 0093 Task 8): at most one approved job a tick.
5. At most one batch of one job. The light lane reads whenever the server is idle; the heavy lane
   (a scan to OCR, a recording) only inside ``DOCUMENT_QUEUE_WINDOW`` (household local time) or for
   a job the owner marked «now» (``document_jobs.mark_now``). A batch needs ``DOCUMENT_QUEUE_MIN_FREE_MB``
   of free memory (unknown free memory starts none, and is logged once).

**The store** (D-1, D-6, D-12) is ``document_queue_store``'s: this loop only picks the oldest
approved job that is not parked and lends the store its gate, log, refusal and folder delete
(``_Host``). A failure of ours there is logged by type, retried and parked as a reading's is. The
repair of a crash (``document_queue_store.repair_stored``) is the loop's first act. Approved jobs
wait while the queue is switched off (``DOCUMENT_QUEUE_ENABLED``) and are repaired when it runs
again.

A batch reads ``DOCUMENT_QUEUE_BATCH_PAGES`` units from where the job stopped through
``document_range.read_range``, staging each unit as it arrives; a request that arrives meanwhile
sets the cancel event, the child dies and the job simply stays ``reading``, to be read again from
the first unit not staged. A recording (always the heavy lane) is read the same way by
``document_range_media.read_recording_range``, ``DOCUMENT_QUEUE_BATCH_MINUTES`` windows at a time: the
child only decodes them and the transcriber the lifespan injected (the server's own Whisper; this
module never imports the speech module) hears each one while idle. A minute with no speech is an
empty unit, and a recording in which nothing was heard is refused as ``NO_SPEECH`` once its last
minute is staged. After a batch the job is refused (a closed reason, its folder deleted), or
a unit is counted as failed (the third refuses the job), or it moves to the heavy lane (its pages
need the OCR), or it is ``read`` when every unit is staged.

The server never opens the original: before the child does, ``document_queue_files.check_original``
looks at it (once per job and process by hash, then by ``lstat``), and a missing or changed original
ends the job with a closed reason, before any read. Two things that look does not see, accepted:
an in-place rewrite that keeps the size, the time and the file index between two batches is not
seen (the child still runs the gate on every batch, and the store re-hashes before it keeps the
file, Task 8); and a turn that arrives between the last idle check and the cancel watcher costs one
child that is killed at once (it is cancelled before it reads, and the job stays ``reading``).

A failure is a unit's three times in a row: ``document_jobs.unit_failures`` counts failures at the
job's next unread unit and staging a unit past it clears the count in the same write, so isolated failures at
different pages never refuse a document. An unexpected error, and a child that cannot be started
(the machine's failure, ``RangeOutcome.unavailable``), never refuse a job: it is logged by its type,
the job stays ``reading`` and the next tick tries again; after ``MAX_RETRIES`` in a row this process
parks that job for ``PARK_FOR`` and then tries it once more (a failure of the transcriber of a recording
is one of them: a fault of the GPU while Ollama holds it must not park a night's work until the server
restarts). Every step logs ``event=document.job`` with closed fields only (the job's
id, state, lane, unit counts, a closed outcome, a closed reason, the error's type, the time it
took), never a name, a path or a text. The module is over the size guideline because it is the tick
and its memory; the repository is ``document_jobs``, the look at the original is
``document_queue_files`` and the files' safety is ``document_inbox_files``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time as time_of_day, timedelta
from enum import StrEnum
import logging
import time
from typing import TYPE_CHECKING, Final

from server import db
from server.idle_gate import idle_gate
from server.memory import document_inbox_files as files, document_queue_store as store
from server.memory.conversation_record import has_open_record
from server.memory.document_extract import MINUTES
from server.memory.document_gate import (
    CLOSED_REASONS,
    NO_SPEECH,
    UNREADABLE,
    DocumentFileFormat,
    DocumentRefusedError,
)
from server.memory.document_inbox import intake_once
from server.memory.document_jobs import (
    EVENT,
    REFUSAL_REASONS,
    REVIEW_EXPIRED,
    UNREADABLE_PAGES,
    DocumentJob,
    JobMovedError,
    JobState,
    Lane,
    StagedUnit,
    advance,
    approved_jobs,
    claim_next,
    count_unit_failure,
    ended_ids,
    extracted_from_units,
    finish,
    finished_ids,
    latest_ended_at,
    now_utc,
    read_older_than,
    set_lane,
    set_units_total,
    stage_unit,
    staged_units,
)
from server.memory.document_queue_files import (
    QUEUE_DIR,
    Original,
    OriginalRefusedError,
    check_original,
)
from server.memory.document_range import (
    MIN_UNITS_PROJECTED,
    RangeOutcome,
    projected_too_many_sections,
    read_range,
)
from server.memory.document_range_media import Transcribe, read_recording_range
from server.memory.document_reread import queue_rereads
from server.memory.document_sections import SECTION_MAX_CHARS, TOO_LONG, cut_sections, max_sections
from server.memory.household_time import household_zone
from server.memory.owner_credentials import get_ready_owner
from server.settings import settings
from server.system_memory import available_ram_mb
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    import httpx

    from server.memory.document_range import UnitSink

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_RETRIES",
    "MAX_UNIT_FAILURES",
    "PARK_FOR",
    "REREAD_PLAN_EVERY",
    "ChildUnavailableError",
    "in_window",
    "run_tick",
    "sections_so_far",
    "start_queue",
    "stop_queue",
    "wait_after",
    "window_bounds",
]

#: Failed units after which a job is refused as unreadable.
MAX_UNIT_FAILURES: Final = 3
#: Errors of ours, in a row on one job, after which this process parks it.
MAX_RETRIES: Final = 3
#: How long a parked job is left alone before one more try. Long enough that a fault that stays (a
#: bug, a model that cannot load) costs one batch every quarter of an hour, not three tries every pause
#: for the whole night; short enough that one that clears (Ollama gave the GPU back, memory freed)
#: is retried some twenty times inside the five-hour window (``DOCUMENT_QUEUE_WINDOW``).
PARK_FOR: Final = timedelta(minutes=15)
#: How often the worker plans the re-reads of the sources an older reader read (Task 10): at its
#: first tick and then rarely, since each one copies an original into ``queue/``.
REREAD_PLAN_EVERY: Final = timedelta(hours=6)
#: Every reason a refusal may carry; a child's refusal outside it is shown as ``UNREADABLE``.
_KNOWN_REASONS: Final = REFUSAL_REASONS | CLOSED_REASONS

_task: asyncio.Task[None] | None = None


class ChildUnavailableError(Exception):
    """The machine could not start the child: not the file's failure, so the job is retried."""


class _Outcome(StrEnum):
    """What one step of the worker came to, in closed terms (the ``outcome`` of its log line)."""

    PARTIAL = "partial"
    READ = "read"
    PREEMPTED = "preempted"
    UNIT_FAILED = "unit_failed"
    REFUSED = "refused"
    HEAVY = "heavy"
    ERROR = "error"
    PARKED = "parked"
    FOLDER_LEFT = "folder_left"
    EXPIRED = "expired"
    GONE = "gone"
    CLEANED = "cleaned"
    MEMORY_UNKNOWN = "memory_unknown"
    MEMORY_LOW = "memory_low"
    STORED = "stored"
    REPAIRED = "repaired"
    NO_OWNER = "no_owner"
    ORIGINAL_LOST = "original_lost"


#: The outcomes logged as a warning: something of ours that needs a look.
_WARNINGS: Final = frozenset(
    {
        _Outcome.ERROR,
        _Outcome.PARKED,
        _Outcome.FOLDER_LEFT,
        _Outcome.NO_OWNER,
        _Outcome.ORIGINAL_LOST,
    }
)


@dataclass(frozen=True)
class _Batch:
    """A batch's outcome and how many units of the job are staged once it is done."""

    outcome: RangeOutcome
    reached: int


@dataclass(frozen=True)
class _Step:
    """One logged step; ``lane`` defaults to the job's own and counts to what the job holds."""

    outcome: _Outcome
    state: JobState | None = None
    lane: Lane | None = None
    units_done: int | None = None
    units_total: int | None = None
    reason: str | None = None
    error: str | None = None
    job_id: int | None = None


@dataclass
class _State:
    """What the worker remembers in this process; none of it survives a restart."""

    batches: int = 0
    verified: dict[int, Original] = field(default_factory=dict)
    retries: Counter[int] = field(default_factory=Counter)
    parked_until: dict[int, datetime] = field(default_factory=dict)
    memory: _Outcome | None = None
    stuck_folders: set[int] = field(default_factory=set)
    ended_seen: str = ""  # the newest end a completed checkpoint was made after
    owner_missing: bool = False  # «no owner is ready» was said already
    rereads_planned: datetime | None = None  # when the re-reads were last planned


_state = _State()


@dataclass
class _Stager:
    """The sink of a batch: stages each unit and remembers the last index handed over."""

    job_id: int
    last: int = -1

    async def __call__(self, index: int, text: str, confidence: float | None) -> None:
        """Stage one unit (an upsert, so a unit read again leaves no second row)."""
        await stage_unit(self.job_id, index, text, confidence)
        self.last = max(self.last, index)


# --- the window, the pause and the sections ------------------------------------------------------


def window_bounds(text: str) -> tuple[time_of_day, time_of_day]:
    """The two times of a ``HH:MM-HH:MM`` window (``Settings`` has validated the text)."""
    start, end = text.split("-")
    return time_of_day.fromisoformat(start), time_of_day.fromisoformat(end)


def in_window(now: datetime) -> bool:
    """Whether *now*, in the household's local time, is inside the heavy lane's window.

    The window may cross midnight; one that ends where it starts is never open.

    Args:
        now: An aware instant.
    """
    start, end = window_bounds(settings.document_queue_window)
    local = now.astimezone(household_zone()).time()
    if start <= end:
        return start <= local < end
    return local >= start or local < end


def wait_after(*, ran_batch: bool) -> float:
    """Seconds the loop waits before its next tick: the pause after a batch, else the poll."""
    return settings.document_queue_pause_s if ran_batch else settings.document_queue_poll_s


def sections_so_far(stored: DocumentFileFormat, units: Sequence[StagedUnit]) -> int:
    """How many sections the units read so far will be cut into, as the store will cut them.

    Args:
        stored: The job's stored format.
        units: The staged units, in order.

    Returns:
        The count; one more than the format's cap when the units already pass it.
    """
    text = extracted_from_units(stored, units)
    try:
        return len(cut_sections(text, max_chars=SECTION_MAX_CHARS))
    except DocumentRefusedError:
        return max_sections(stored) + 1


# --- the log -------------------------------------------------------------------------------------


def _job_label(job: DocumentJob | None, step: _Step, lane: Lane | None) -> str:
    """« (job 7, pdf, light, normal, 10/87)»: what the console line says of a job, closed words only.

    The level is the owner's, or the suggested one until the owner reviews the job. A step that
    knows only the number says only it, and one with no job says nothing.
    """
    if job is None:
        return "" if step.job_id is None else f" (job {step.job_id})"
    parts = [f"job {job.id}", job.format, lane or job.lane, job.level or job.suggested_level]
    if step.units_done is not None and step.units_total:
        parts.append(f"{step.units_done}/{step.units_total}")
    return f" ({', '.join(parts)})"


def _log_step(job: DocumentJob | None, step: _Step, started: float | None = None) -> None:
    """Log one step with closed fields only (never a name, a path, a text or an error's message)."""
    lane = step.lane or (None if job is None else job.lane)
    elapsed = None if started is None else int((time.perf_counter() - started) * 1000)
    failed = step.outcome in _WARNINGS
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "Document queue: %s%s",
        step.outcome.value,
        _job_label(job, step, lane),
        extra={
            "event": EVENT,
            "job_id": step.job_id if job is None else job.id,
            "state": None if step.state is None else step.state.value,
            "lane": None if lane is None else lane.value,
            "format": None if job is None else job.format,
            "level": None if job is None else job.level or job.suggested_level,
            "units_done": step.units_done,
            "units_total": step.units_total,
            "outcome": step.outcome.value,
            "reason": step.reason,
            "error": step.error,
            "duration_ms": elapsed,
        },
    )


# --- ending a job --------------------------------------------------------------------------------


async def _delete_folder(job_id: int, state: JobState) -> bool:
    """Delete a job's folder with the safe delete of the intake; log once if it stays.

    Args:
        job_id: The job, whose folder is ``queue/<job_id>/``.
        state: The state the job ended in, for the log line.

    Returns:
        Whether the folder is gone.
    """
    queue = settings.documents_dir / QUEUE_DIR
    if await asyncio.to_thread(files.discard_job_folder, queue, queue / str(job_id)):
        _state.stuck_folders.discard(job_id)
        return True
    if job_id not in _state.stuck_folders:  # once, not every tick
        _state.stuck_folders.add(job_id)
        _log_step(None, _Step(_Outcome.FOLDER_LEFT, state=state, job_id=job_id))
    return False


async def _refuse(job: DocumentJob, reason: str, started: float) -> None:
    """End a job as refused with a closed reason and delete its file (D-22)."""
    closed = reason if reason in _KNOWN_REASONS else UNREADABLE
    await finish(job.id, JobState.REFUSED, reason=closed)
    _state.verified.pop(job.id, None)
    await _delete_folder(job.id, JobState.REFUSED)
    _log_step(job, _Step(_Outcome.REFUSED, state=JobState.REFUSED, reason=closed), started)


# --- one batch -----------------------------------------------------------------------------------


async def _cancel_on_request(cancel: asyncio.Event) -> None:
    """Set *cancel* the moment a request is in flight (the gate's ``busy`` event)."""
    await idle_gate.busy.wait()
    cancel.set()


async def _read_units(
    job: DocumentJob,
    original: Original,
    now: datetime,
    transcribe: Transcribe,
    on_unit: UnitSink,
    cancel: asyncio.Event,
) -> RangeOutcome:
    """Read the next units of the job: minutes of a recording, pages of anything else.

    A recording's windows are heard only while the gate is idle, asked with this tick's *now*
    (an instant that is older than the batch can only make the gate look busier, never idler).
    """
    if original.rule.stored in MINUTES:
        return await read_recording_range(
            original.path,
            original.rule,
            job.units_done,
            settings.document_queue_batch_minutes,
            transcribe=transcribe,
            on_unit=on_unit,
            cancel=cancel,
            idle=lambda: idle_gate.is_idle(now),
        )
    return await read_range(
        original.path,
        original.rule,
        job.units_done,
        settings.document_queue_batch_pages,
        on_unit=on_unit,
        cancel=cancel,
    )


async def _run_batch(
    job: DocumentJob, original: Original, now: datetime, transcribe: Transcribe
) -> _Batch:
    """Read one batch of units, stopped at once by a request that arrives meanwhile."""
    cancel = asyncio.Event()
    stager = _Stager(job.id)
    watcher = asyncio.create_task(_cancel_on_request(cancel))
    _state.batches += 1
    try:
        outcome = await _read_units(job, original, now, transcribe, stager, cancel)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    return _Batch(outcome, max(job.units_done, stager.last + 1))


async def _too_many_sections(job: DocumentJob, batch: _Batch) -> bool:
    """Whether the job, kept at its pace so far, will cut into more sections than its cap.

    Counted from the staged units the way the store will cut them (``sections_so_far``). Nothing is
    fetched before ``MIN_UNITS_PROJECTED`` units are read (the rule's own threshold).
    """
    total = batch.outcome.units_total
    if total <= 0 or batch.reached < min(MIN_UNITS_PROJECTED, total):
        return False
    units = await staged_units(job.id)
    return projected_too_many_sections(
        sections_so_far=await asyncio.to_thread(sections_so_far, job.format, units),
        units_done=batch.reached,
        units_total=total,
        stored=job.format,
    )


async def _unit_failed(job: DocumentJob, batch: _Batch, started: float) -> None:
    """Count a failure at the job's next unit; the third in a row at it refuses the job."""
    if await count_unit_failure(job.id) >= MAX_UNIT_FAILURES:
        # A recording has minutes, not pages: the gate's own «No pude leer ese archivo.».
        await _refuse(job, UNREADABLE if job.format in MINUTES else UNREADABLE_PAGES, started)
        return
    step = _Step(_Outcome.UNIT_FAILED, JobState.READING, units_done=batch.reached)
    _log_step(job, step, started)


async def _heard_nothing(job: DocumentJob) -> bool:
    """Whether a recording's staged minutes are all empty (no speech in it, ``docs add``'s rule)."""
    if job.format not in MINUTES:
        return False
    return not any(unit.text.strip() for unit in await staged_units(job.id))


async def _finish_reading(job: DocumentJob, reached: int, total: int, started: float) -> None:
    """Every unit is staged: the job is ``read``, or refused when a recording holds no speech."""
    if await _heard_nothing(job):
        await _refuse(job, NO_SPEECH, started)
        return
    await advance(job.id, JobState.READ)
    _state.verified.pop(job.id, None)
    _log_step(job, _Step(_Outcome.READ, JobState.READ, None, reached, total), started)


async def _after_units(job: DocumentJob, batch: _Batch, started: float) -> None:
    """Decide what a batch that read well means for the job: refuse, finish, move or go on."""
    total, reached = batch.outcome.units_total, batch.reached
    if total and total != job.units_total:
        await set_units_total(job.id, total)
    if await _too_many_sections(job, batch):
        await _refuse(job, TOO_LONG, started)
    elif total and reached >= total and not batch.outcome.end_unproven:
        await _finish_reading(job, reached, total, started)
    elif batch.outcome.ocr_units and job.lane is Lane.LIGHT:
        await set_lane(job.id, Lane.HEAVY)  # it continues in the window, or with «now»
        step = _Step(_Outcome.HEAVY, JobState.READING, Lane.HEAVY, reached, total)
        _log_step(job, step, started)
    else:
        outcome = _Outcome.PREEMPTED if batch.outcome.cancelled else _Outcome.PARTIAL
        _log_step(job, _Step(outcome, JobState.READING, None, reached, total), started)


async def _settle(job: DocumentJob, batch: _Batch, started: float) -> None:
    """Apply a batch's outcome to the job."""
    outcome = batch.outcome
    if outcome.unavailable:
        raise ChildUnavailableError
    if outcome.failed_unit is not None:
        await _unit_failed(job, batch, started)
    elif outcome.refusal is not None:
        await _refuse(job, outcome.refusal, started)
    else:
        await _after_units(job, batch, started)


async def _read_checked(
    job: DocumentJob, now: datetime, started: float, transcribe: Transcribe
) -> None:
    """Check the job's original, look at the gate again and read one batch."""
    try:
        original = await asyncio.to_thread(
            check_original, settings.documents_dir, job, _state.verified.get(job.id)
        )
    except OriginalRefusedError as refused:
        await _refuse(job, refused.reason, started)
        return
    _state.verified[job.id] = original
    if not idle_gate.is_idle(now):  # a turn began while a big file was hashed
        return
    await _settle(job, await _run_batch(job, original, now, transcribe), started)


def _note_failure(
    job: DocumentJob,
    exc: Exception,
    now: datetime,
    started: float,
    state: JobState = JobState.READING,
) -> None:
    """Log an error of ours by its type; after ``MAX_RETRIES`` in a row park the job for ``PARK_FOR``.

    The count is kept through a park, so the one try after it that fails again parks the job again
    (logged once per park); only a batch (or a store) that works forgets it.
    """
    _state.retries[job.id] += 1
    error = type(exc).__name__
    _log_step(job, _Step(_Outcome.ERROR, state, error=error), started)
    if _state.retries[job.id] >= MAX_RETRIES:
        _state.parked_until[job.id] = now + PARK_FOR
        _state.verified.pop(job.id, None)
        _log_step(job, _Step(_Outcome.PARKED, state, error=error))


def _forget(job_id: int) -> None:
    """Drop what the worker keeps in memory for a job that is not its to read any more."""
    _state.retries.pop(job_id, None)
    _state.parked_until.pop(job_id, None)
    _state.verified.pop(job_id, None)


async def _guarded(
    job: DocumentJob,
    now: datetime,
    state: JobState,
    work: Callable[[float], Awaitable[None]],
) -> None:
    """Run one step of a job (a batch, a store): an error of ours leaves it where it is, for a retry.

    Args:
        job: The claimed job.
        now: The tick's instant (a park is counted from it).
        state: The state the job is in, for the log lines.
        work: The step; it is given the time it started, for its log line.
    """
    started = time.perf_counter()
    try:
        await work(started)
    except JobMovedError as moved:
        if job.id in await finished_ids([job.id]):  # the owner cancelled it under the step
            _forget(job.id)
            _log_step(job, _Step(_Outcome.GONE, JobState.CANCELLED))
        else:  # moved some other way: an error of ours to see, and the job waits for the next tick
            _note_failure(job, moved, now, started, state)
    except Exception as exc:  # the one boundary: a bug of ours must not refuse a document
        _note_failure(job, exc, now, started, state)
    else:
        _state.retries.pop(job.id, None)
        _state.parked_until.pop(job.id, None)


async def _read_batch(job: DocumentJob, now: datetime, transcribe: Transcribe) -> None:
    """Run one batch of a claimed job; an error of ours leaves it ``reading`` for a retry."""
    await _guarded(
        job,
        now,
        JobState.READING,
        lambda started: _read_checked(job, now, started, transcribe),
    )


# --- storing an approved job (the work is ``document_queue_store``'s) ----------------------------


class _Host:
    """What the loop lends the store: this module's gate, log lines, refusal and folder delete."""

    def is_idle(self, now: datetime) -> bool:
        """Whether nobody is talking to the robot at *now* (the shared idle gate)."""
        return idle_gate.is_idle(now)

    def stored(self, job: DocumentJob, started: float, *, repaired: bool = False) -> None:
        """Log that the job ended ``stored`` (or was repaired after a crash)."""
        outcome = _Outcome.REPAIRED if repaired else _Outcome.STORED
        _log_step(job, _Step(outcome, JobState.STORED), started)

    def original_lost(self, job: DocumentJob) -> None:
        """Log a stored job whose original could not be kept (closed fields, a warning)."""
        _log_step(job, _Step(_Outcome.ORIGINAL_LOST, JobState.APPROVED))

    def failed(self, job: DocumentJob | None, error: str) -> None:
        """Log a failure of ours by its type name; the next tick repeats the step."""
        state = None if job is None else JobState.APPROVED
        _log_step(job, _Step(_Outcome.ERROR, state, error=error))

    async def refuse(self, job: DocumentJob, reason: str, started: float) -> None:
        """End the job as refused with a closed reason and delete its folder."""
        await _refuse(job, reason, started)

    async def delete_folder(self, job_id: int, state: JobState) -> bool:
        """Delete the job's folder with the safe delete of the intake."""
        return await _delete_folder(job_id, state)

    def forget_job(self, job_id: int) -> None:
        """Drop what the worker keeps in memory for a job that ended."""
        _forget(job_id)


_HOST: Final = _Host()


async def _store_one(now: datetime, http_client: httpx.AsyncClient) -> None:
    """Store the oldest approved job this process has not parked (at most one a tick)."""
    parked = {job_id for job_id, until in _state.parked_until.items() if until > now}
    waiting = [job for job in await approved_jobs() if job.id not in parked]
    if not waiting:
        return
    owner = await get_ready_owner()
    if owner is None:
        if not _state.owner_missing:  # said once, not every tick
            _state.owner_missing = True
            _log_step(waiting[0], _Step(_Outcome.NO_OWNER, JobState.APPROVED))
        return
    _state.owner_missing = False
    job = waiting[0]
    await _guarded(
        job,
        now,
        JobState.APPROVED,
        lambda started: store.store_checked(_HOST, job, owner, now, started, http_client),
    )


# --- one tick ------------------------------------------------------------------------------------


def _enough_memory() -> bool:
    """Whether a batch may start: the free memory is known and at or above the floor.

    What is wrong is logged when it changes, not every tick.
    """
    free = available_ram_mb()
    if free is not None and free >= settings.document_queue_min_free_mb:
        _state.memory = None
        return True
    kind = _Outcome.MEMORY_UNKNOWN if free is None else _Outcome.MEMORY_LOW
    if _state.memory is not kind:
        _state.memory = kind
        _log_step(None, _Step(kind))
    return False


async def _claim(now: datetime) -> DocumentJob | None:
    """The next job this tick may read: the light lane, and the heavy one in its window or marked."""
    inside = in_window(now)
    return await claim_next(
        frozenset(Lane) if inside else frozenset({Lane.LIGHT}),
        only_marked=frozenset() if inside else frozenset({Lane.HEAVY}),
        skip_ids=frozenset(job_id for job_id, until in _state.parked_until.items() if until > now),
    )


async def _expire_reviews(now: datetime) -> None:
    """Cancel every read job the owner left unreviewed for ``DOCUMENT_QUEUE_REVIEW_DAYS``."""
    cutoff = instant_text(now - timedelta(days=settings.document_queue_review_days))
    for job in await read_older_than(cutoff):
        try:
            await finish(job.id, JobState.CANCELLED, reason=REVIEW_EXPIRED)
        except ValueError:  # the owner approved or cancelled it in the meantime
            continue
        _state.verified.pop(job.id, None)
        await _delete_folder(job.id, JobState.CANCELLED)
        _log_step(job, _Step(_Outcome.EXPIRED, state=JobState.CANCELLED, reason=REVIEW_EXPIRED))


def _job_folders(queue: Path) -> list[int]:
    """The ids named by the numeric entries of the queue folder (``queue/<job_id>/``)."""
    try:
        return [
            int(entry.name)
            for entry in queue.iterdir()
            if entry.name.isascii() and entry.name.isdecimal()
        ]
    except OSError:
        return []


async def _clean_ended_folders() -> None:
    """Delete the folder of each ended job that still has one: a cancel, or one that stayed stuck."""
    queue = settings.documents_dir / QUEUE_DIR
    ended = await ended_ids(await asyncio.to_thread(_job_folders, queue))
    for job_id in sorted(ended):
        if await _delete_folder(job_id, JobState.CANCELLED):
            _forget(job_id)
            _log_step(None, _Step(_Outcome.CLEANED, job_id=job_id))


async def _checkpoint_after_ends() -> None:
    """Checkpoint the log when a job ended since the last time (ADR 0038 decision 4).

    The owner's tool erases a cancelled job's text in its transaction and leaves the checkpoint to
    this process, whether or not a folder is left to delete; an expiry or a refusal checkpoints in
    ``finish`` already, and this one is then a second, cheap pass. The newest end is read before the
    checkpoint, so an end that lands during it is seen again next tick. An end counts as seen only
    when the checkpoint completed: one a reader postponed stays owed to the next tick.
    """
    newest = await latest_ended_at()
    if newest is not None and newest > _state.ended_seen and await db.checkpoint_wal_until_done():
        _state.ended_seen = newest


async def _tidy(now: datetime) -> None:
    """The owner's side of the queue: expire the reviews nobody did, clean the ended jobs' folders.

    An error of its own is logged by its type and goes no further, like the intake's.
    """
    try:
        await _expire_reviews(now)
        await _clean_ended_folders()
        await _checkpoint_after_ends()
    except Exception as exc:  # the tidy-up must not stop the reading
        _log_step(None, _Step(_Outcome.ERROR, error=type(exc).__name__))


async def _take_from_inbox(now: datetime) -> None:
    """Let the intake take one file; an error of its own is logged by type and goes no further."""
    try:
        await intake_once(now)
    except Exception as exc:  # the intake may still raise a database error after its job row
        _log_step(None, _Step(_Outcome.ERROR, error=type(exc).__name__))


async def _plan_rereads(now: datetime) -> None:
    """Queue the re-reads of the sources an older reader read, at start-up and then every few hours.

    An error of its own is logged by its type and goes no further; the next planning tries again.
    """
    planned = _state.rereads_planned
    if planned is not None and now - planned < REREAD_PLAN_EVERY:
        return
    _state.rereads_planned = now
    try:
        await queue_rereads()
    except Exception as exc:  # the planning must not stop the reading
        _log_step(None, _Step(_Outcome.ERROR, error=type(exc).__name__))


async def run_tick(now: datetime, transcribe: Transcribe, http_client: httpx.AsyncClient) -> None:
    """Run one tick of the worker: the inbox, one approved job to store, then one batch of one job.

    Nothing runs unless the server is idle (no request in flight, the quiet period over, no open
    conversation). It never raises: an error is logged by its type and the next tick goes on.

    Args:
        now: The current time, passed in so a test drives the gate and the window with a clock.
        transcribe: The server's own Whisper for one window of a recording — WAV bytes (16 kHz,
            mono, int16) to text — injected so this module never imports the speech module.
        http_client: The lifespan's shared HTTP client, which the store asks Ollama through to
            fit sections to the model's window (this module builds none of its own).
    """
    if not idle_gate.is_idle(now):
        return
    try:
        if await has_open_record():
            return
        await _tidy(now)
        await _take_from_inbox(now)
        await _store_one(now, http_client)
        await _plan_rereads(now)
        if not _enough_memory():
            return
        job = await _claim(now)
        if job is not None:
            await _read_batch(job, now, transcribe)
    except Exception as exc:  # a tick that fails must not end the loop
        _log_step(None, _Step(_Outcome.ERROR, error=type(exc).__name__))


async def _repair_quietly() -> None:
    """Run the store's repair; an error is logged by its type and the worker starts anyway."""
    try:
        await store.repair_stored(_HOST)
    except Exception as exc:  # the tick repeats what the repair could not do
        _log_step(None, _Step(_Outcome.ERROR, error=type(exc).__name__))


async def _loop(
    *,
    transcribe: Transcribe,
    http_client: httpx.AsyncClient,
    clock: Callable[[], datetime] = now_utc,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Repair what a crash left, then tick forever: the pause after a batch, else the poll."""
    await _repair_quietly()
    while True:
        before = _state.batches
        await run_tick(clock(), transcribe, http_client)
        await sleep(wait_after(ran_batch=_state.batches != before))


def start_queue(*, transcribe: Transcribe, http_client: httpx.AsyncClient) -> None:
    """Schedule the worker as an asyncio task; idempotent.

    Args:
        transcribe: The server's own Whisper for one window of a recording (the lifespan passes
            ``stt.transcribe_recording_window``): WAV bytes — 16 kHz, mono, int16 — to its text.
        http_client: The lifespan's shared HTTP client (the store fits sections through it).
    """
    global _task  # noqa: PLW0603
    if _task is None or _task.done():
        _task = asyncio.create_task(
            _loop(transcribe=transcribe, http_client=http_client), name="document_queue"
        )
        logger.info("Document queue started")


async def stop_queue() -> None:
    """Cancel and await the worker; idempotent. A batch in flight is killed with its child."""
    global _task  # noqa: PLW0603
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    finally:
        _task = None
    logger.info("Document queue stopped")
