"""The database half of the document inbox: the job row of a staged file (Plan 0093 Task 2, N-11).

``document_inbox`` is the tick and the files; this module is what the intake asks of the database
once a file is staged, hashed and gated. ``record`` looks the hash up in the loaded sources, writes
the job row (queued, queued as a re-read of an older source, or refused) and says what a live job
that already holds the same bytes means for the file. ``cancel`` ends a job whose file could not be
placed. Nothing here touches a file or logs one: the caller does both, with closed fields only.

Rules this module keeps:

* A source already loaded by the current pipeline refuses the bytes as a duplicate; one loaded by an
  older pipeline makes a re-read job that keeps the source's level (D-24).
* The unique index on live hashes is the arbiter of "a live job already holds these bytes": the
  insert is attempted and the violation is the answer, so two ticks cannot both win.
* Only bytes that are not refused can be adopted. When the row cannot be written because a live job
  holds the hash, ``Recorded.twin`` names that job if it is ``queued`` with the same stored format
  and the bytes are fine; the caller adopts the file into it only if its folder has no original
  (the crash between a job row and the move of its file). A refused file never reaches ``twin``,
  so refused bytes never end another job.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from server import db
from server.memory.document_jobs import (
    DUPLICATE,
    DocumentJobExistsError,
    JobState,
    NewJob,
    finish,
    insert_job,
    live_jobs,
)
from server.memory.document_store import current_pipeline_version, source_by_hash

if TYPE_CHECKING:
    from server.memory.document_gate import DocumentFileFormat
    from server.memory.document_jobs import Lane
    from server.memory.document_store import DocumentLevel

logger = logging.getLogger(__name__)

__all__ = ["Recorded", "cancel", "record"]


@dataclass(frozen=True)
class Recorded:
    """What writing the job row of a staged file came to.

    Attributes:
        job_id: The new job's id, or ``None`` when a live job already holds these bytes.
        refusal: The closed reason the job ends refused with, or ``None`` when it is not refused.
        reread: Whether the job re-reads a source an older pipeline loaded.
        twin: The live ``queued`` job with the same hash and stored format that blocked the insert,
            only when the bytes are not refused; ``None`` otherwise.
    """

    job_id: int | None
    refusal: str | None
    reread: bool = False
    twin: int | None = None


async def _queued_twin(sha256: str, stored_format: DocumentFileFormat) -> int | None:
    """The id of the live ``queued`` job of these bytes and format, if there is one."""
    for job in await live_jobs():
        if job.file_sha256 == sha256:
            queued = job.state is JobState.QUEUED and job.format == stored_format
            return job.id if queued else None
    return None


async def record(
    owner: int,
    *,
    file_name: str,
    level: DocumentLevel,
    stored_format: DocumentFileFormat,
    sha256: str,
    lane: Lane,
    refusal: str | None,
) -> Recorded:
    """Write the job row of a staged file, or learn that a live job already holds its bytes.

    Args:
        owner: The owner's entity id (whose loaded sources are looked at).
        file_name: The cleaned file name the job keeps until it ends.
        level: The level the inbox folder suggests.
        stored_format: The stored format of the file's rule.
        sha256: The file's SHA-256.
        lane: The job's lane.
        refusal: The gate's closed reason, or ``None`` when the gate passed the file.

    Returns:
        The new job's id (a refused job has one too) with the reason it will be refused, or
        ``job_id=None`` when a live job holds the bytes (then ``twin`` may name it).

    Raises:
        Exception: Any database error: nothing was written, and the caller gives the file back.
    """
    reread: tuple[int, DocumentLevel] | None = None
    stored = await source_by_hash(owner_entity_id=owner, file_sha256=sha256)
    if stored is not None:
        source_id, version, source_level = stored
        if version == current_pipeline_version():
            refusal = DUPLICATE
        else:
            reread = (source_id, source_level)
    job = NewJob(
        file_sha256=sha256,
        file_name=file_name,
        format=stored_format,
        lane=lane,
        suggested_level=level if reread is None else reread[1],
        units_total=0,
        replaces_source_id=None if reread is None else reread[0],
    )
    try:
        async with db.transaction() as conn:
            job_id = await insert_job(conn, job)
    except DocumentJobExistsError:
        twin = await _queued_twin(sha256, stored_format) if refusal is None else None
        return Recorded(job_id=None, refusal=refusal, twin=twin)
    return Recorded(job_id=job_id, refusal=refusal, reread=reread is not None)


async def cancel(job_id: int) -> None:
    """Cancel a job whose file could not be placed: no refusal text for a file that is fine."""
    try:
        await finish(job_id, JobState.CANCELLED)
    except Exception as exc:  # the file is given back anyway; a queued row with no file is Task 5's
        logger.warning("Document intake: a job could not be cancelled: %s", type(exc).__name__)
