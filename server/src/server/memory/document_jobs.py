"""The document loading queue's repository: the only SQL on ``document_jobs`` and its units.

A job is one file the owner asked to load. Its ``state`` walks ``queued``, ``reading``, ``read``,
``approved`` and ends ``stored``, ``refused`` or ``cancelled`` (the final states); ``_TRANSITIONS``
is the whole table of legal moves and every function below names the move it makes. While a job
is read, each unit (a page, a minute, a sheet) is staged as a row, so a reading a restart
interrupted goes on from the last unit; a job that ends deletes its units in the same transaction
and erases its file name, title and date, then checkpoints the write-ahead log until it is done, so
no text of an ended job outlives it (ADR 0038). Nothing
here logs a file name, a title or a text: a state change logs the job id, the two states and the
closed refusal reason, and every field that may hold one of them is out of its ``repr``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from enum import StrEnum
import logging
import sqlite3
from typing import TYPE_CHECKING, Final, cast, get_args

from server import db
from server.exceptions import BrainMemoryError
from server.memory import document_gate
from server.memory.document_gate import DocumentFileFormat
from server.memory.document_store import DocumentLevel
from server.timestamps import day_text, instant_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    import aiosqlite


logger = logging.getLogger(__name__)

__all__ = [
    "DUPLICATE",
    "FINAL_STATES",
    "LIVE_STATES",
    "REFUSAL_REASONS",
    "DocumentJob",
    "DocumentJobExistsError",
    "JobApproval",
    "JobState",
    "Lane",
    "NewJob",
    "StagedUnit",
    "advance",
    "approve",
    "claim_next",
    "finish",
    "insert_job",
    "live_jobs",
    "stage_unit",
    "staged_units",
]

#: The SQLite error name of a violated unique index (the live-file index of migration 026).
_UNIQUE_VIOLATION: Final = "SQLITE_CONSTRAINT_UNIQUE"
#: The log event of every state change of a job.
_EVENT: Final = "document.job"

#: Refusals of the queue itself, closed Spanish sentences like ``document_gate.CLOSED_REASONS``.
DUPLICATE: Final = "Ese documento ya está cargado o esperando en la cola."
#: The reasons of the queue's own refusals; a refusal may also carry any gate reason.
REFUSAL_REASONS: Final = frozenset({DUPLICATE})
_ALLOWED_REASONS: Final = REFUSAL_REASONS | document_gate.CLOSED_REASONS


class JobState(StrEnum):
    """Where a job stands; ``stored``, ``refused`` and ``cancelled`` are final."""

    QUEUED = "queued"
    READING = "reading"
    READ = "read"
    APPROVED = "approved"
    STORED = "stored"
    REFUSED = "refused"
    CANCELLED = "cancelled"


class Lane(StrEnum):
    """Which worker reads a job: the cheap lane, or the one that needs the heavy models."""

    LIGHT = "light"
    HEAVY = "heavy"


LIVE_STATES: Final = frozenset(
    {JobState.QUEUED, JobState.READING, JobState.READ, JobState.APPROVED}
)
FINAL_STATES: Final = frozenset({JobState.STORED, JobState.REFUSED, JobState.CANCELLED})
# Every legal move. A preempted job simply stays ``reading``; a final job moves no more.
_TRANSITIONS: Final[Mapping[JobState, frozenset[JobState]]] = {
    JobState.QUEUED: frozenset({JobState.READING, JobState.REFUSED, JobState.CANCELLED}),
    JobState.READING: frozenset({JobState.READ, JobState.REFUSED, JobState.CANCELLED}),
    JobState.READ: frozenset({JobState.APPROVED, JobState.REFUSED, JobState.CANCELLED}),
    JobState.APPROVED: frozenset({JobState.STORED, JobState.REFUSED, JobState.CANCELLED}),
    JobState.STORED: frozenset(),
    JobState.REFUSED: frozenset(),
    JobState.CANCELLED: frozenset(),
}
_LIVE_MARKS: Final = ", ".join("?" for _ in LIVE_STATES)
_LIVE_VALUES: Final = tuple(sorted(state.value for state in LIVE_STATES))
_JOB_COLUMNS: Final = (
    "id, file_sha256, file_name, format, lane, suggested_level, state, units_total, units_done, "
    "unit_failures, refusal_reason, replaces_source_id, title, level, document_date"
)


class DocumentJobExistsError(BrainMemoryError):
    """A live job already holds a file with the same hash."""


@dataclass(frozen=True)
class NewJob:
    """One job to queue; its ``repr`` never shows the file name.

    Attributes:
        file_sha256: The file's SHA-256 (64 hex characters).
        file_name: The original name, kept only to suggest a title.
        format: The stored format the file will be read as.
        lane: The lane that reads it.
        suggested_level: The level the reading suggests for the owner to confirm.
        units_total: How many units (pages, minutes, sheets) the file has, 0 when unknown.
        replaces_source_id: The source a re-read or an approved new version replaces, or ``None``.
    """

    file_sha256: str
    file_name: str = field(repr=False)
    format: DocumentFileFormat
    lane: Lane
    suggested_level: DocumentLevel
    units_total: int
    replaces_source_id: int | None = None


@dataclass(frozen=True)
class JobApproval:
    """What the owner approves for a read job; its ``repr`` never shows the title.

    Attributes:
        title: The document's title, 1 to 120 characters.
        level: The level the document is stored at.
        document_date: The day the document is about, or ``None`` when the owner gave none.
    """

    title: str = field(repr=False)
    level: DocumentLevel
    document_date: date | None = None


@dataclass(frozen=True)
class StagedUnit:
    """One unit read so far; its ``repr`` never shows the text.

    Attributes:
        unit_index: Its place in the file, from 0.
        text: Its text.
        ocr_confidence: The lowest OCR line confidence of its text (0 to 1), or ``None``.
    """

    unit_index: int
    text: str = field(repr=False)
    ocr_confidence: float | None = None


@dataclass(frozen=True)
class DocumentJob:
    """One job as the queue reads it; its ``repr`` never shows the file name or the title.

    ``file_name``, ``title`` and ``document_date`` are ``None`` once the job has ended (``finish``
    erases them); ``live_jobs`` returns live jobs, whose file name is always set.
    """

    id: int
    file_sha256: str
    file_name: str | None = field(repr=False)
    format: DocumentFileFormat
    lane: Lane
    suggested_level: DocumentLevel
    state: JobState
    units_total: int
    units_done: int
    unit_failures: int
    refusal_reason: str | None
    replaces_source_id: int | None
    title: str | None = field(repr=False)
    level: DocumentLevel | None
    document_date: date | None


def _instant() -> str:
    """The current instant as the 32-character UTC text every writer stores.

    Read here and not through ``cognition.clock``: a ``memory`` module does not import the
    cognition layer (an architecture guard).
    """
    return instant_text(datetime.now(UTC))


_FORMATS: Final[frozenset[str]] = frozenset(get_args(DocumentFileFormat.__value__))
_LEVELS: Final[frozenset[str]] = frozenset(get_args(DocumentLevel.__value__))


def _format_of(value: str) -> DocumentFileFormat:
    """Narrow a stored format; the table's CHECK keeps it in the set, this proves it."""
    if value not in _FORMATS:
        raise ValueError("a stored job has an unknown format")
    return cast("DocumentFileFormat", value)


def _level_of(value: str) -> DocumentLevel:
    """Narrow a stored level; the table's CHECK keeps it in the set, this proves it."""
    if value not in _LEVELS:
        raise ValueError("a stored job has an unknown level")
    return cast("DocumentLevel", value)


def _job_from(row: sqlite3.Row | tuple[object, ...]) -> DocumentJob:
    """Build a job from a row of ``_JOB_COLUMNS``."""
    return DocumentJob(
        id=int(str(row[0])),
        file_sha256=str(row[1]),
        file_name=None if row[2] is None else str(row[2]),
        format=_format_of(str(row[3])),
        lane=Lane(str(row[4])),
        suggested_level=_level_of(str(row[5])),
        state=JobState(str(row[6])),
        units_total=int(str(row[7])),
        units_done=int(str(row[8])),
        unit_failures=int(str(row[9])),
        refusal_reason=None if row[10] is None else str(row[10]),
        replaces_source_id=None if row[11] is None else int(str(row[11])),
        title=None if row[12] is None else str(row[12]),
        level=None if row[13] is None else _level_of(str(row[13])),
        document_date=None if row[14] is None else date.fromisoformat(str(row[14])),
    )


def _log_change(
    job_id: int, before: JobState | None, after: JobState, reason: str | None = None
) -> None:
    """Log one state change with closed fields only (never a file name, a title or a text)."""
    logger.info(
        "Document job %d: %s -> %s",
        job_id,
        "new" if before is None else before.value,
        after.value,
        extra={
            "event": _EVENT,
            "job_id": job_id,
            "from_state": None if before is None else before.value,
            "to_state": after.value,
            "reason": reason,
        },
    )


def _check_reason(target: JobState, reason: str | None) -> None:
    """Check the closed reason: a refusal needs one, a cancellation may carry one, no other does."""
    if target is JobState.REFUSED:
        if reason not in _ALLOWED_REASONS:
            raise ValueError("a refusal needs one of the closed reasons")
    elif target is JobState.CANCELLED:
        if reason is not None and reason not in _ALLOWED_REASONS:
            raise ValueError("a cancellation's reason must be one of the closed reasons")
    elif reason is not None:
        raise ValueError("only a refusal or a cancellation carries a reason")


async def _current_state(conn: aiosqlite.Connection, job_id: int) -> JobState:
    cursor = await conn.execute("SELECT state FROM document_jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        raise ValueError("no such job")
    return JobState(str(row[0]))


async def _require_move(conn: aiosqlite.Connection, job_id: int, target: JobState) -> JobState:
    """Return the job's state, refusing a move the transition table does not allow."""
    current = await _current_state(conn, job_id)
    if target not in _TRANSITIONS[current]:
        raise ValueError(f"a job cannot move from {current.value} to {target.value}")
    return current


async def insert_job(conn: aiosqlite.Connection, job: NewJob) -> int:
    """Queue a job inside the caller's transaction: no job -> ``queued``.

    The state change is logged here, so a caller that then rolls back has logged a job that does
    not exist; none of the callers does.

    Args:
        conn: The connection of an open write transaction.
        job: The job.

    Returns:
        The new job id.

    Raises:
        DocumentJobExistsError: If a live job already holds a file with the same hash.
    """
    now = _instant()
    try:
        cursor = await conn.execute(
            "INSERT INTO document_jobs (file_sha256, file_name, format, lane, suggested_level, "
            "state, units_total, replaces_source_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job.file_sha256,
                job.file_name,
                job.format,
                job.lane.value,
                job.suggested_level,
                JobState.QUEUED.value,
                job.units_total,
                job.replaces_source_id,
                now,
                now,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # The kind of constraint, not a word of its message: a malformed hash also names the column.
        if exc.sqlite_errorname == _UNIQUE_VIOLATION:
            raise DocumentJobExistsError("A live job already holds this file") from exc
        raise
    job_id = int(cursor.lastrowid or 0)
    await cursor.close()
    _log_change(job_id, None, JobState.QUEUED)
    return job_id


async def _oldest(
    conn: aiosqlite.Connection, state: JobState, lanes: list[str]
) -> DocumentJob | None:
    marks = ", ".join("?" for _ in lanes)
    cursor = await conn.execute(
        f"SELECT {_JOB_COLUMNS} FROM document_jobs "  # noqa: S608
        f"WHERE state = ? AND lane IN ({marks}) ORDER BY id LIMIT 1",
        (state.value, *lanes),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None else _job_from(row)


async def claim_next(lanes: frozenset[Lane]) -> DocumentJob | None:
    """Take the next job of *lanes* to read: ``queued`` -> ``reading``, or a resume.

    The oldest job already ``reading`` comes first (a restart left it there; no state changes);
    otherwise the oldest ``queued`` one moves to ``reading``. Oldest is the lowest id.

    Args:
        lanes: The lanes this worker reads.

    Returns:
        The job, or ``None`` when no job of those lanes is reading or queued.
    """
    names = sorted(lane.value for lane in lanes)
    if not names:
        return None
    # Read first, without the write lock: an idle worker polling an empty queue must not contend
    # with the owner's approval or a turn's write. Only a queued row to move opens a transaction.
    conn = db.get_conn()
    resumed = await _oldest(conn, JobState.READING, names)
    if resumed is not None:
        return resumed
    if await _oldest(conn, JobState.QUEUED, names) is None:
        return None
    async with db.transaction() as write:
        resumed = await _oldest(write, JobState.READING, names)  # checked again under the lock
        if resumed is not None:
            return resumed
        queued = await _oldest(write, JobState.QUEUED, names)
        if queued is None:
            return None
        await write.execute(
            "UPDATE document_jobs SET state = ?, updated_at = ? WHERE id = ?",
            (JobState.READING.value, _instant(), queued.id),
        )
    _log_change(queued.id, JobState.QUEUED, JobState.READING)
    return replace(queued, state=JobState.READING)


async def stage_unit(job_id: int, unit_index: int, text: str, ocr_confidence: float | None) -> None:
    """Keep one unit's text of a job being read, replacing the one at that index (no state change).

    A job's ``units_done`` is the number of units staged, so a unit read again does not count twice.

    Args:
        job_id: A job in ``reading``.
        unit_index: The unit's place in the file, from 0.
        text: Its text.
        ocr_confidence: The lowest OCR line confidence of its text (0 to 1), or ``None``.

    Raises:
        ValueError: If the index or the confidence is out of range, the job does not exist or is
            not ``reading``.
    """
    if unit_index < 0:
        raise ValueError("a unit index starts at 0")
    if ocr_confidence is not None and not 0.0 <= ocr_confidence <= 1.0:
        raise ValueError("an OCR confidence is between 0 and 1")
    async with db.transaction() as conn:
        if await _current_state(conn, job_id) is not JobState.READING:
            raise ValueError("a unit is staged only on a job that is reading")
        await conn.execute(
            "INSERT INTO document_job_units (job_id, unit_index, text, ocr_confidence) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (job_id, unit_index) "
            "DO UPDATE SET text = excluded.text, ocr_confidence = excluded.ocr_confidence",
            (job_id, unit_index, text, ocr_confidence),
        )
        await conn.execute(
            "UPDATE document_jobs SET updated_at = ?, units_done = "
            "(SELECT COUNT(*) FROM document_job_units WHERE job_id = ?) WHERE id = ?",
            (_instant(), job_id, job_id),
        )


async def staged_units(job_id: int) -> list[StagedUnit]:
    """Return the units staged for a job, in order (no state change)."""
    cursor = await db.get_conn().execute(
        "SELECT unit_index, text, ocr_confidence FROM document_job_units "
        "WHERE job_id = ? ORDER BY unit_index",
        (job_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        StagedUnit(
            unit_index=int(row[0]),
            text=str(row[1]),
            ocr_confidence=None if row[2] is None else float(row[2]),
        )
        for row in rows
    ]


async def live_jobs() -> list[DocumentJob]:
    """Return the jobs not in a final state, oldest first (no state change)."""
    cursor = await db.get_conn().execute(
        f"SELECT {_JOB_COLUMNS} FROM document_jobs "  # noqa: S608
        f"WHERE state IN ({_LIVE_MARKS}) ORDER BY id",
        _LIVE_VALUES,
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_job_from(row) for row in rows]


async def advance(job_id: int, state: JobState, *, reason: str | None = None) -> None:
    """Move a job on: ``queued`` -> ``reading`` -> ``read``, or any live job to a final state.

    A final target is ``finish``: the units go and the name, title and date are erased too.
    ``approved`` is not reached here: the owner's title, level and date come with ``approve``.

    Args:
        job_id: The job.
        state: The state to move to.
        reason: A closed reason: required when *state* is ``refused``, optional when it is
            ``cancelled``, not allowed otherwise.

    Raises:
        ValueError: If the job does not exist, the move is not in the table, *state* is
            ``approved``, or the reason does not fit the state.
    """
    if state is JobState.APPROVED:
        raise ValueError("a job is approved with approve(), which carries the owner's answers")
    if state in FINAL_STATES:
        await finish(job_id, state, reason=reason)
        return
    _check_reason(state, reason)
    async with db.transaction() as conn:
        before = await _require_move(conn, job_id, state)
        await _set_state(conn, job_id, state)
    _log_change(job_id, before, state)


async def approve(conn: aiosqlite.Connection, job_id: int, approval: JobApproval) -> None:
    """Record the owner's answers on a read job inside the caller's transaction.

    State change: ``read`` -> ``approved``. The state change is logged here, before the caller's
    commit.

    Args:
        conn: The connection of an open write transaction.
        job_id: The job.
        approval: The title, level and document date the owner approved.

    Raises:
        ValueError: If the job does not exist or is not ``read``.
    """
    before = await _require_move(conn, job_id, JobState.APPROVED)
    cursor = await conn.execute(
        "UPDATE document_jobs SET state = ?, title = ?, level = ?, document_date = ?, "
        "updated_at = ? WHERE id = ? AND state = ?",
        (
            JobState.APPROVED.value,
            approval.title,
            approval.level,
            None if approval.document_date is None else day_text(approval.document_date),
            _instant(),
            job_id,
            JobState.READ.value,
        ),
    )
    changed = cursor.rowcount
    await cursor.close()
    if changed != 1:
        raise ValueError("a job cannot move to approved: it is no longer read")
    _log_change(job_id, before, JobState.APPROVED)


async def finish(job_id: int, state: JobState, *, reason: str | None = None) -> None:
    """End a job: erase what is personal in one durable transaction, then checkpoint the log.

    State change: ``approved`` -> ``stored``, or any live state -> ``refused`` or ``cancelled``.
    In the same transaction the job's units are deleted and its file name, title and document date
    are set to NULL: an ended job keeps its hash, counts, state, reason, lane, format, level and
    times, and no text about a document. The write-ahead log is then checkpointed until it is done
    (ADR 0038 decision 4), as the deletion register does.

    Args:
        job_id: The job.
        state: ``stored``, ``refused`` or ``cancelled``.
        reason: A closed reason: required when *state* is ``refused``, optional when it is
            ``cancelled``, not allowed when it is ``stored``.

    Raises:
        ValueError: If *state* is not final, the job does not exist, the move is not in the table,
            or the reason does not fit the state.
    """
    if state not in FINAL_STATES:
        raise ValueError("finish takes a final state: stored, refused or cancelled")
    _check_reason(state, reason)
    async with db.transaction(durable=True) as conn:
        before = await _require_move(conn, job_id, state)
        await conn.execute(
            "UPDATE document_jobs SET state = ?, refusal_reason = ?, file_name = NULL, "
            "title = NULL, document_date = NULL, updated_at = ? WHERE id = ?",
            (state.value, reason, _instant(), job_id),
        )
        await conn.execute("DELETE FROM document_job_units WHERE job_id = ?", (job_id,))
    _log_change(job_id, before, state, reason)
    await db.checkpoint_wal_until_done()


async def _set_state(conn: aiosqlite.Connection, job_id: int, state: JobState) -> None:
    """Write a live state (``reading`` or ``read``); the final ones go through ``finish``."""
    await conn.execute(
        "UPDATE document_jobs SET state = ?, updated_at = ? WHERE id = ?",
        (state.value, _instant(), job_id),
    )
