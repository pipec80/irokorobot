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
from server.memory.document_extract import MINUTES, TOO_HEAVY, ExtractedText
from server.memory.document_gate import DocumentFileFormat
from server.memory.document_report import HOLDS_A_CODE
from server.memory.document_sections import TOO_LONG
from server.memory.document_store import DocumentLevel
from server.timestamps import day_text, instant_text, parse_instant

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    import aiosqlite


logger = logging.getLogger(__name__)

__all__ = [
    "DUPLICATE",
    "EVENT",
    "FINAL_STATES",
    "LIVE_STATES",
    "ORIGINAL_CHANGED",
    "ORIGINAL_MISSING",
    "REFUSAL_REASONS",
    "REVIEW_EXPIRED",
    "SOURCE_GONE",
    "UNREADABLE_PAGES",
    "AuditHook",
    "DocumentJob",
    "DocumentJobExistsError",
    "ExpectedJob",
    "JobApproval",
    "JobMovedError",
    "JobState",
    "JobStoringError",
    "Lane",
    "NewJob",
    "StagedUnit",
    "advance",
    "approve",
    "approved_jobs",
    "claim_for_store",
    "claim_next",
    "count_unit_failure",
    "ended_ids",
    "extracted_from_units",
    "finish",
    "finished_ids",
    "insert_job",
    "latest_ended_at",
    "live_hashes",
    "live_jobs",
    "mark_now",
    "now_utc",
    "read_older_than",
    "recent_ended",
    "record_stored_source",
    "release_store_claims",
    "require_approved",
    "reread_source_ids",
    "return_approved_to_review",
    "set_lane",
    "set_units_total",
    "stage_unit",
    "staged_units",
    "stored_source_id",
]

#: The SQLite error name of a violated unique index (the live-file index of migration 026).
_UNIQUE_VIOLATION: Final = "SQLITE_CONSTRAINT_UNIQUE"
#: The log event of every state change of a job, and of every step the worker takes on one.
EVENT: Final = "document.job"

#: Refusals of the queue itself, closed Spanish sentences like ``document_gate.CLOSED_REASONS``.
DUPLICATE: Final = "Ese documento ya está cargado o esperando en la cola."
#: The original left ``queue/<job_id>/`` (the folder or the file is gone) before it was read.
ORIGINAL_MISSING: Final = "Ese archivo ya no está en la cola; vuelve a copiarlo."
#: The original is not the file that was queued (another hash, a link, a second name for it).
ORIGINAL_CHANGED: Final = "Ese archivo cambió después de entrar en la cola; vuelve a copiarlo."
#: Pages that failed to read again and again: three failures end the job.
UNREADABLE_PAGES: Final = "Hay páginas que no pude leer tras varios intentos; no lo guardo."
#: A job read and never reviewed for ``DOCUMENT_QUEUE_REVIEW_DAYS``: the worker cancels it.
REVIEW_EXPIRED: Final = "Pasó el plazo de revisión; vuelve a copiar el archivo."
#: The source an approved re-read or new version would replace is not the owner's any more.
SOURCE_GONE: Final = "El documento que se reemplazaría ya no existe; vuelve a revisarlo."
#: The reasons of the queue's own refusals, and those the reading and the review add to the gate's:
#: a page too heavy for the child (``document_extract.TOO_HEAVY``), a document that would cut into
#: more sections than its format allows (``document_sections.TOO_LONG``), the review's «no lo
#: guardo» for a text that holds a code (``document_report.HOLDS_A_CODE``) and the expiry of the
#: review. A refusal may also carry any gate reason.
REFUSAL_REASONS: Final = frozenset(
    {
        DUPLICATE,
        ORIGINAL_MISSING,
        ORIGINAL_CHANGED,
        UNREADABLE_PAGES,
        TOO_HEAVY,
        TOO_LONG,
        HOLDS_A_CODE,
        REVIEW_EXPIRED,
        SOURCE_GONE,
    }
)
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
    "unit_failures, refusal_reason, replaces_source_id, title, level, document_date, read_now, "
    "created_at, updated_at"
)
#: What a statement of the owner's side runs inside the transaction that writes its job row: the
#: admin audit row, so the two are written together or not at all.
type AuditHook = Callable[[aiosqlite.Connection], Awaitable[None]]


class JobMovedError(ValueError):
    """The job is not where the caller saw it: gone, ended, moved on, or changed since it was shown.

    A lost race, not a bug of the caller: the owner's tool says «cambió» for this and nothing else,
    and the worker stops a batch on a job the owner cancelled under it.
    """


class JobStoringError(JobMovedError):
    """The owner's cancel found the job claimed by the server's store: it is being stored.

    The owner's tool says «ya se está guardando» for this and not «cambió»: the job will end
    ``stored`` (or ``refused``) in a moment, and a cancel then would only lose the race.
    """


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
        pipeline_version: The pipeline version a re-read was queued for, or ``None`` (any other
            job, and the re-reads queued before the version was kept): it never blocks a planning.
    """

    file_sha256: str
    file_name: str = field(repr=False)
    format: DocumentFileFormat
    lane: Lane
    suggested_level: DocumentLevel
    units_total: int
    replaces_source_id: int | None = None
    pipeline_version: str | None = None


@dataclass(frozen=True)
class JobApproval:
    """What the owner approves for a read job; its ``repr`` never shows the title.

    Attributes:
        title: The document's title, 1 to 120 characters.
        level: The level the document is stored at.
        document_date: The day the document is about, or ``None`` when the owner gave none.
        replaces_source_id: The stored source the owner said this is a new version of, or ``None``
            to leave what the job already names (a re-read keeps its own).
    """

    title: str = field(repr=False)
    level: DocumentLevel
    document_date: date | None = None
    replaces_source_id: int | None = None


@dataclass(frozen=True)
class ExpectedJob:
    """The file and the units an approval was shown for: it holds only if the job still has them.

    Attributes:
        file_sha256: The job's file hash at the display.
        units_done: The job's staged units at the display.
    """

    file_sha256: str
    units_done: int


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
    erases them); ``live_jobs`` returns live jobs, whose file name is always set. ``read_now`` is the
    owner's mark «read this one now»: it opens the heavy lane for the job outside its window.
    ``created_at`` and ``updated_at`` are when the job was queued and when its row last changed: for
    a ``read`` job nothing touches the row, so ``updated_at`` is when it was read.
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
    read_now: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


def now_utc() -> datetime:
    """The current aware UTC instant: the one clock of the document modules.

    Read here and not through ``cognition.clock``: a ``memory`` module does not import the
    cognition layer (an architecture guard), and the worker's loop uses this one too.
    """
    return datetime.now(UTC)


def _instant() -> str:
    """The current instant as the 32-character UTC text every writer stores."""
    return instant_text(now_utc())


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
        read_now=bool(row[15]),
        created_at=parse_instant(str(row[16])),
        updated_at=parse_instant(str(row[17])),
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
            "event": EVENT,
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
        raise JobMovedError("no such job")
    return JobState(str(row[0]))


async def _is_claimed(conn: aiosqlite.Connection, job_id: int) -> bool:
    """Whether the store holds the job: it claimed it, or it already wrote the job's source.

    The second half outlives the claim (a restart clears ``storing``): a job that names its stored
    source cannot be cancelled either, whatever the table's CHECK would say.
    """
    cursor = await conn.execute(
        "SELECT storing, stored_source_id FROM document_jobs WHERE id = ?", (job_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None and (bool(row[0]) or row[1] is not None)


async def _require_move(conn: aiosqlite.Connection, job_id: int, target: JobState) -> JobState:
    """Return the job's state, refusing a move the transition table does not allow."""
    current = await _current_state(conn, job_id)
    if target not in _TRANSITIONS[current]:
        raise JobMovedError(f"a job cannot move from {current.value} to {target.value}")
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
            "state, units_total, replaces_source_id, pipeline_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job.file_sha256,
                job.file_name,
                job.format,
                job.lane.value,
                job.suggested_level,
                JobState.QUEUED.value,
                job.units_total,
                job.replaces_source_id,
                job.pipeline_version,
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


@dataclass(frozen=True)
class _Eligible:
    """The ``WHERE`` terms (and their values) saying which jobs one claim may take."""

    sql: str
    values: tuple[str | int, ...]


def _marks(values: Sequence[object]) -> str:
    return ", ".join("?" for _ in values)


def _eligible(
    lanes: frozenset[Lane],
    only_marked: frozenset[Lane],
    skip_formats: frozenset[DocumentFileFormat],
    skip_ids: frozenset[int],
) -> _Eligible | None:
    """The terms of a claim, or ``None`` when no lane can be read at all."""
    open_lanes = sorted(lane.value for lane in lanes)
    marked = sorted(lane.value for lane in only_marked - lanes)
    terms: list[str] = []
    values: list[str | int] = []
    if open_lanes:
        terms.append(f"lane IN ({_marks(open_lanes)})")
        values += open_lanes
    if marked:
        terms.append(f"(lane IN ({_marks(marked)}) AND read_now = 1)")
        values += marked
    if not terms:
        return None
    sql = f"({' OR '.join(terms)})"
    if skip_formats:
        sql += f" AND format NOT IN ({_marks(sorted(skip_formats))})"
        values += sorted(skip_formats)
    if skip_ids:
        sql += f" AND id NOT IN ({_marks(sorted(skip_ids))})"
        values += sorted(skip_ids)
    return _Eligible(sql, tuple(values))


async def _oldest(
    conn: aiosqlite.Connection, state: JobState, eligible: _Eligible
) -> DocumentJob | None:
    cursor = await conn.execute(
        f"SELECT {_JOB_COLUMNS} FROM document_jobs "  # noqa: S608
        f"WHERE state = ? AND {eligible.sql} ORDER BY id LIMIT 1",
        (state.value, *eligible.values),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None else _job_from(row)


async def claim_next(
    lanes: frozenset[Lane],
    *,
    only_marked: frozenset[Lane] = frozenset(),
    skip_formats: frozenset[DocumentFileFormat] = frozenset(),
    skip_ids: frozenset[int] = frozenset(),
) -> DocumentJob | None:
    """Take the next job of *lanes* to read: ``queued`` -> ``reading``, or a resume.

    The oldest job already ``reading`` comes first (a restart left it there; no state changes);
    otherwise the oldest ``queued`` one moves to ``reading``. Oldest is the lowest id. A lane in
    *only_marked* (and not in *lanes*) lends only the jobs the owner marked «now» (``mark_now``),
    whether they are reading or queued.

    Args:
        lanes: The lanes this worker reads whatever the mark.
        only_marked: The lanes it reads only for the jobs marked «now».
        skip_formats: Stored formats it does not read (the worker has no reader for them yet).
        skip_ids: Jobs it has given up on in this process.

    Returns:
        The job, or ``None`` when no eligible job is reading or queued.
    """
    eligible = _eligible(lanes, only_marked, skip_formats, skip_ids)
    if eligible is None:
        return None
    # Read first, without the write lock: an idle worker polling an empty queue must not contend
    # with the owner's approval or a turn's write. Only a queued row to move opens a transaction.
    conn = db.get_conn()
    resumed = await _oldest(conn, JobState.READING, eligible)
    if resumed is not None:
        return resumed
    if await _oldest(conn, JobState.QUEUED, eligible) is None:
        return None
    async with db.transaction() as write:
        resumed = await _oldest(write, JobState.READING, eligible)  # checked again under the lock
        if resumed is not None:
            return resumed
        queued = await _oldest(write, JobState.QUEUED, eligible)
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
    A new unit also resets ``unit_failures`` to 0 in the same write: the job got past the unit it
    had failed at.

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
            raise JobMovedError("a unit is staged only on a job that is reading")
        await conn.execute(
            "INSERT INTO document_job_units (job_id, unit_index, text, ocr_confidence) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (job_id, unit_index) "
            "DO UPDATE SET text = excluded.text, ocr_confidence = excluded.ocr_confidence",
            (job_id, unit_index, text, ocr_confidence),
        )
        # One write: a unit that is new moves the job past the unit it may have failed at, so the
        # failures at that unit end with it (a unit staged again changes neither count).
        await conn.execute(
            "UPDATE document_jobs SET updated_at = ?, "
            "unit_failures = CASE WHEN "
            "(SELECT COUNT(*) FROM document_job_units WHERE job_id = ?) > units_done "
            "THEN 0 ELSE unit_failures END, "
            "units_done = (SELECT COUNT(*) FROM document_job_units WHERE job_id = ?) WHERE id = ?",
            (_instant(), job_id, job_id, job_id),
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


def extracted_from_units(stored: DocumentFileFormat, units: Sequence[StagedUnit]) -> ExtractedText:
    """The text of a job, rebuilt from its staged units as ``docs add`` would have extracted it.

    The one place that decides how units become a document: the worker counts the sections of it,
    the owner's review shows and prepares it, and the store (Task 8) cuts and stores it. A page
    or a sheet is one unit; a recording's minutes are joined into one page (an empty minute adds
    nothing), because ``docs add`` stores a recording as one page, not a page a minute.

    Args:
        stored: The job's stored format.
        units: The staged units, in order.

    Returns:
        The extracted text, with each unit's OCR confidence where the format has pages.
    """
    if stored in MINUTES:
        return ExtractedText(
            stored, ("\n".join(unit.text for unit in units if unit.text),), (None,)
        )
    return ExtractedText(
        stored,
        tuple(unit.text for unit in units),
        tuple(unit.ocr_confidence for unit in units),
    )


_WAITING_OR_READING: Final = frozenset({JobState.QUEUED, JobState.READING})
_READING: Final = frozenset({JobState.READING})


async def _update_job(
    conn: aiosqlite.Connection,
    job_id: int,
    allowed: frozenset[JobState],
    assignment: str,
    value: int | str,
    what: str,
) -> None:
    """Set one column of a job whose state is in *allowed*, inside the caller's transaction.

    Args:
        conn: The connection of an open write transaction.
        job_id: The job.
        allowed: The states the write may be made in.
        assignment: ``"<column> = ?"``, written by this module, never by a caller.
        value: What the placeholder takes.
        what: The write, for the error when the state is wrong.

    Raises:
        ValueError: If the job does not exist or is in a state outside *allowed*.
    """
    state = await _current_state(conn, job_id)
    if state not in allowed:
        raise JobMovedError(f"{what}: the job is {state.value}")
    await conn.execute(
        f"UPDATE document_jobs SET {assignment}, updated_at = ? WHERE id = ?",  # noqa: S608
        (value, _instant(), job_id),
    )


async def mark_now(conn: aiosqlite.Connection, job_id: int) -> None:
    """Mark a job «read this one now» inside the caller's transaction (no state change).

    The worker then reads it in the heavy lane outside the night window too. The CLI writes it
    while the server runs (Plan 0093 Task 7); marking twice is no error.

    Args:
        conn: The connection of an open write transaction.
        job_id: A job that is ``queued`` or ``reading``.

    Raises:
        ValueError: If the job does not exist or is not ``queued`` or ``reading``.
    """
    await _update_job(
        conn,
        job_id,
        _WAITING_OR_READING,
        "read_now = ?",
        1,
        "a job is marked now only while it is read",
    )


async def set_lane(job_id: int, lane: Lane) -> None:
    """Move a job that is ``queued`` or ``reading`` to another lane (no state change).

    Args:
        job_id: The job.
        lane: The lane that reads it from now on.

    Raises:
        ValueError: If the job does not exist or is not ``queued`` or ``reading``.
    """
    async with db.transaction() as conn:
        await _update_job(
            conn,
            job_id,
            _WAITING_OR_READING,
            "lane = ?",
            lane.value,
            "a lane changes before the job is read",
        )


async def set_units_total(job_id: int, units_total: int) -> None:
    """Record how many units the child counted in a job that is ``reading`` (no state change).

    Args:
        job_id: The job.
        units_total: The pages (or 1) of the file; at least 0.

    Raises:
        ValueError: If *units_total* is negative, the job does not exist or is not ``reading``.
    """
    if units_total < 0:
        raise ValueError("a file has zero units or more")
    async with db.transaction() as conn:
        await _update_job(
            conn,
            job_id,
            _READING,
            "units_total = ?",
            units_total,
            "units are counted while reading",
        )


async def count_unit_failure(job_id: int) -> int:
    """Count one failure at the job's next unread unit and return the count (no state change).

    The count is of consecutive failures at the same unit: ``stage_unit`` resets it when the job
    reads past that unit, so isolated failures never add up to the third (the worker refuses the
    job at the third).

    Args:
        job_id: The job, ``reading``.

    Returns:
        How many times in a row the job has failed at its next unread unit.

    Raises:
        ValueError: If the job does not exist or is not ``reading``.
    """
    async with db.transaction() as conn:
        await _update_job(
            conn,
            job_id,
            _READING,
            "unit_failures = unit_failures + ?",
            1,
            "a failure counts while reading",
        )
        cursor = await conn.execute(
            "SELECT unit_failures FROM document_jobs WHERE id = ?", (job_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
    return 0 if row is None else int(row[0])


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


async def live_hashes() -> frozenset[str]:
    """Every file hash a live job holds (a job that may still store, or keep, that file)."""
    cursor = await db.get_conn().execute(
        f"SELECT DISTINCT file_sha256 FROM document_jobs WHERE state IN ({_LIVE_MARKS})",  # noqa: S608
        _LIVE_VALUES,
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return frozenset(str(row[0]) for row in rows)


async def _jobs_where(clause: str, values: Sequence[object]) -> list[DocumentJob]:
    """The jobs a ``WHERE`` clause (written in this module, never by a caller) selects, by id."""
    cursor = await db.get_conn().execute(
        f"SELECT {_JOB_COLUMNS} FROM document_jobs WHERE {clause} ORDER BY id",  # noqa: S608
        tuple(values),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_job_from(row) for row in rows]


async def read_older_than(cutoff: str) -> list[DocumentJob]:
    """Return the ``read`` jobs whose row last changed before *cutoff* (the review expired).

    Args:
        cutoff: A 32-character UTC instant (``timestamps.instant_text``).
    """
    return await _jobs_where("state = ? AND updated_at < ?", (JobState.READ.value, cutoff))


async def recent_ended(since: str) -> list[DocumentJob]:
    """Return the refused and cancelled jobs with a closed reason that ended at or after *since*.

    Such a job keeps its hash, counts, state, reason and times and no name (``finish`` erased it).

    Args:
        since: A 32-character UTC instant.
    """
    return await _jobs_where(
        "state IN (?, ?) AND refusal_reason IS NOT NULL AND updated_at >= ?",
        (JobState.REFUSED.value, JobState.CANCELLED.value, since),
    )


async def finished_ids(job_ids: Sequence[int]) -> set[int]:
    """Return which of *job_ids* are refused or cancelled jobs (their folder may be deleted)."""
    if not job_ids:
        return set()
    cursor = await db.get_conn().execute(
        f"SELECT id FROM document_jobs WHERE state IN (?, ?) AND id IN ({_marks(job_ids)})",  # noqa: S608
        (JobState.REFUSED.value, JobState.CANCELLED.value, *job_ids),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {int(row[0]) for row in rows}


async def ended_ids(job_ids: Sequence[int]) -> set[int]:
    """Return which of *job_ids* ended in any way (stored, refused or cancelled).

    The worker deletes the folder of each: a stored job whose folder could not be deleted when it
    ended is cleaned later, like a refused one.
    """
    if not job_ids:
        return set()
    ended = sorted(state.value for state in FINAL_STATES)
    cursor = await db.get_conn().execute(
        f"SELECT id FROM document_jobs WHERE state IN ({_marks(ended)}) "  # noqa: S608
        f"AND id IN ({_marks(job_ids)})",
        (*ended, *job_ids),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {int(row[0]) for row in rows}


async def reread_source_ids(
    states: Collection[JobState], *, pipeline_version: str | None = None
) -> frozenset[int]:
    """Return the sources that have a job in one of *states* reading their own bytes again.

    A job counts only when its file hash is its source's: a re-read (of the kept original or of
    the same file dropped again), never an owner's new version of the document. An ended job keeps
    its hash and state, which is how the planner remembers a re-read that was cancelled or refused.

    Args:
        states: The job states to look at (``LIVE_STATES``, or the refused and cancelled ones).
        pipeline_version: Count only the jobs recorded for this pipeline version (a job with no
            version never matches); ``None`` counts them all.
    """
    wanted = sorted(state.value for state in states)
    version_clause = "" if pipeline_version is None else " AND j.pipeline_version = ?"
    params = (*wanted, *(() if pipeline_version is None else (pipeline_version,)))
    cursor = await db.get_conn().execute(
        "SELECT DISTINCT j.replaces_source_id FROM document_jobs j "  # noqa: S608
        "JOIN document_sources s ON s.id = j.replaces_source_id AND s.file_sha256 = j.file_sha256 "
        f"WHERE j.state IN ({_marks(wanted)}){version_clause}",
        params,
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return frozenset(int(row[0]) for row in rows)


async def approved_jobs() -> list[DocumentJob]:
    """Return the approved jobs, oldest first: the ones the server stores at its next idle tick."""
    return await _jobs_where("state = ?", (JobState.APPROVED.value,))


async def claim_for_store(job_id: int) -> None:
    """Mark an approved job as being stored, in a short transaction of its own.

    The server's store calls it before it writes anything it cannot take back (the deletion of the
    source a re-read replaces is written to the register first). From then on the owner's cancel is
    refused with ``JobStoringError``; the claim ends with the job (``finish`` clears it) or with
    ``release_store_claims``. Claiming twice is no error: one worker stores one job at a time.

    The claim is committed under ``synchronous=FULL``: the register line of the deletion the store
    is about to promise is ``fsync``-ed, and at the replay after a power cut the claim is the only
    thing that exempts this job from the deletion of the source it replaces. A claim a cut lost
    would end the job with the old version deleted and no new one stored. The FULL commit also
    makes every earlier commit durable (the approval), the log being sequential.

    Raises:
        JobMovedError: If the job does not exist or is not ``approved`` (the owner cancelled it).
    """
    async with db.transaction(durable=True) as conn:
        cursor = await conn.execute(
            "UPDATE document_jobs SET storing = 1 WHERE id = ? AND state = ?",
            (job_id, JobState.APPROVED.value),
        )
        claimed = cursor.rowcount
        await cursor.close()
        if claimed != 1:
            state = await _current_state(conn, job_id)
            raise JobMovedError(f"a job is stored only while it is approved, not {state.value}")


async def record_stored_source(conn: aiosqlite.Connection, job_id: int, source_id: int) -> None:
    """Record, inside the transaction that writes a source, that it is this job's own.

    Raises:
        JobMovedError: If the job does not exist or is not ``approved``.
    """
    cursor = await conn.execute(
        "UPDATE document_jobs SET stored_source_id = ? WHERE id = ? AND state = ?",
        (source_id, job_id, JobState.APPROVED.value),
    )
    changed = cursor.rowcount
    await cursor.close()
    if changed != 1:
        raise JobMovedError("a job is stored only while it is approved")


async def stored_source_id(job_id: int) -> int | None:
    """The source the server wrote for this job, or ``None`` (none yet, or it was deleted since)."""
    cursor = await db.get_conn().execute(
        "SELECT stored_source_id FROM document_jobs WHERE id = ?", (job_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None or row[0] is None else int(row[0])


async def release_store_claims(job_id: int | None = None) -> None:
    """Take back the store's claim: on one job whose store failed, or on all after a restart.

    Args:
        job_id: The job whose store failed before it wrote anything; ``None`` for every job (the
            start-up repair: a claim a crash left means nothing to the new process).
    """
    async with db.transaction() as conn:
        if job_id is None:
            await conn.execute("UPDATE document_jobs SET storing = 0 WHERE storing = 1")
        else:
            await conn.execute("UPDATE document_jobs SET storing = 0 WHERE id = ?", (job_id,))


async def require_approved(conn: aiosqlite.Connection, job_id: int) -> None:
    """Check inside the caller's transaction that the job is still ``approved`` (compare and set).

    The store calls it before it writes the source, so a job the owner cancelled meanwhile stores
    nothing.

    Raises:
        JobMovedError: If the job does not exist or is in another state.
    """
    state = await _current_state(conn, job_id)
    if state is not JobState.APPROVED:
        raise JobMovedError(f"a job is stored only while it is approved, not {state.value}")


async def return_approved_to_review(conn: aiosqlite.Connection) -> int:
    """Send back to the owner's review what was approved and not yet stored (after a restore).

    State change: ``approved`` -> ``read``, outside the worker's moves. A restored database does
    not know what happened after its backup: the document may have been stored and then deleted,
    so it is stored again only on a new approval. A job that already wrote its source stays: the
    worker finishes it without writing anything.

    Args:
        conn: The connection of an open write transaction.

    Returns:
        How many jobs went back.
    """
    cursor = await conn.execute(
        "UPDATE document_jobs SET state = ?, title = NULL, level = NULL, document_date = NULL, "
        "storing = 0, updated_at = ? WHERE state = ? AND stored_source_id IS NULL",
        (JobState.READ.value, _instant(), JobState.APPROVED.value),
    )
    returned = cursor.rowcount
    await cursor.close()
    return returned


async def latest_ended_at() -> str | None:
    """The newest ``updated_at`` of a job that ended (stored, refused or cancelled), or ``None``.

    The worker compares it with the one it last checkpointed at: a job that ended since (the
    owner's cancel writes its erase and leaves the checkpoint to the server) is owed one.
    """
    ended = sorted(state.value for state in FINAL_STATES)
    cursor = await db.get_conn().execute(
        f"SELECT MAX(updated_at) FROM document_jobs WHERE state IN ({_marks(ended)})",  # noqa: S608
        tuple(ended),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None or row[0] is None else str(row[0])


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


async def approve(
    conn: aiosqlite.Connection,
    job_id: int,
    approval: JobApproval,
    *,
    expect: ExpectedJob | None = None,
) -> None:
    """Record the owner's answers on a read job inside the caller's transaction.

    State change: ``read`` -> ``approved``. The state change is logged here, before the caller's
    commit. With *expect* the write is a compare-and-set: the row must still hold the file hash and
    the unit count the owner was shown (a job read again or swapped meanwhile is not approved).

    Args:
        conn: The connection of an open write transaction.
        job_id: The job.
        approval: The title, level, document date and replaced source the owner approved.
        expect: What the owner was shown, or ``None`` for no check beyond ``read``.

    Raises:
        ValueError: If the job does not exist, is not ``read``, or no longer matches *expect*.
    """
    before = await _require_move(conn, job_id, JobState.APPROVED)
    guard = (
        (None, None, None, None)
        if expect is None
        else (expect.file_sha256, expect.file_sha256, expect.units_done, expect.units_done)
    )
    cursor = await conn.execute(
        "UPDATE document_jobs SET state = ?, title = ?, level = ?, document_date = ?, "
        "replaces_source_id = COALESCE(?, replaces_source_id), updated_at = ? "
        "WHERE id = ? AND state = ? AND (? IS NULL OR file_sha256 = ?) "
        "AND (? IS NULL OR units_done = ?)",
        (
            JobState.APPROVED.value,
            approval.title,
            approval.level,
            None if approval.document_date is None else day_text(approval.document_date),
            approval.replaces_source_id,
            _instant(),
            job_id,
            JobState.READ.value,
            *guard,
        ),
    )
    changed = cursor.rowcount
    await cursor.close()
    if changed != 1:
        raise JobMovedError("a job cannot move to approved: it changed since it was shown")
    _log_change(job_id, before, JobState.APPROVED)


async def finish(
    job_id: int,
    state: JobState,
    *,
    reason: str | None = None,
    audit: AuditHook | None = None,
    checkpoint: bool = True,
) -> None:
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
        audit: Run inside the same transaction, after the job's rows changed: the owner's cancel
            writes its audit row there, so both land or neither does.
        checkpoint: Whether to checkpoint the log afterwards. The owner's tool passes ``False``
            while the server runs: the erase is in its transaction (``secure_delete``) and the
            server's worker checkpoints when it deletes the ended job's folder.

    Raises:
        JobStoringError: If *state* is ``cancelled`` and the server's store has claimed the job.
        JobMovedError: If the job does not exist or the move is not in the table.
        ValueError: If *state* is not final or the reason does not fit the state.
    """
    if state not in FINAL_STATES:
        raise ValueError("finish takes a final state: stored, refused or cancelled")
    _check_reason(state, reason)
    async with db.transaction(durable=True) as conn:
        before = await _require_move(conn, job_id, state)
        if state is JobState.CANCELLED and await _is_claimed(conn, job_id):
            raise JobStoringError("the job is being stored")
        await conn.execute(
            "UPDATE document_jobs SET state = ?, refusal_reason = ?, file_name = NULL, "
            "title = NULL, document_date = NULL, storing = 0, updated_at = ? WHERE id = ?",
            (state.value, reason, _instant(), job_id),
        )
        await conn.execute("DELETE FROM document_job_units WHERE job_id = ?", (job_id,))
        if audit is not None:
            await audit(conn)
    _log_change(job_id, before, state, reason)
    if checkpoint:
        await db.checkpoint_wal_until_done()


async def _set_state(conn: aiosqlite.Connection, job_id: int, state: JobState) -> None:
    """Write a live state (``reading`` or ``read``); the final ones go through ``finish``."""
    await conn.execute(
        "UPDATE document_jobs SET state = ?, updated_at = ? WHERE id = ?",
        (state.value, _instant(), job_id),
    )
