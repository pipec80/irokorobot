"""Reading again when the reader changes (Plan 0093 Task 10, ADR 0043 decision 9, D-23, D-24).

Every stored source carries the pipeline version it was read by (``extractor=...;chunker=...;
contextualizer=...;embedding=...``, or ``legacy``). When the current version differs, the stages are
compared one by one and each source needs exactly one of two things:

* **Re-embedding** (only the contextualizer and/or the embedding model changed): its sections are
  embedded again in place by the background job, no original needed (deviation 2 of ADR 0043).
  ``prepare_reembeds`` makes the backfill pick up the sections of a source whose header changed
  (their model is forgotten; the old vectors stay searchable meanwhile, because the model is the same
  the space is the same, so the search is not told to ignore them) and puts
  ``pending:<model>`` in the embedding stage of its version, which is how a crash midway resumes
  without starting over. If the model is changed meanwhile, the sections not embedded yet take back
  the old model's name, so the search's guard sees them.
  ``complete_reembeds`` sets the current version once every section of the source carries the
  configured model's vector or was refused by it. A changed *model* needs no preparation: its
  sections already carry the old model name, and ``count_sections_of_another_model`` keeps the
  document search to words until they are all embedded.
* **A re-read** (the extractor changed, the chunker changed for the source's format, or the source
  is ``legacy``): the source with a kept original gets a heavy-lane job whose file is a **copy**
  of it (``queue_rereads``); the
  original stays in ``originals/``. The job waits in ``docs pending`` for the owner (D-23). A source
  without an original is listed by ``docs queue`` («sin original») and the same file dropped again
  in the inbox becomes its re-read (D-24, ``document_inbox``).

A chunker change that cut only some formats differently (``_CHUNKER_FORMATS``, Plan 0094 P-4)
asks nothing of the other sources: they go the first way with no section forgotten and no model
call, and ``complete_reembeds`` moves their version.

A re-read the owner cancelled or the worker refused is remembered by the ended job's row, which keeps
its hash, its state and the pipeline version it was queued for: a source with such a row for the
*current* version is not planned again, and a newer reader asks again. A job with no version (one
the owner's file made, not a queued re-read) never blocks. The owner brings a re-read back by
dropping the file or with ``docs replace``.

Nothing here logs a title, a file name or a path: counts only.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging
import shutil
from typing import TYPE_CHECKING, Final

from server import db
from server.memory import document_inbox_files as files
from server.memory.document_gate import DocumentRefusedError, rule_for
from server.memory.document_jobs import (
    LIVE_STATES,
    DocumentJobExistsError,
    JobState,
    Lane,
    NewJob,
    insert_job,
    reread_source_ids,
)
from server.memory.document_originals import OriginalChangedError, find_kept
from server.memory.document_queue_files import ORIGINAL_STEM, QUEUE_DIR
from server.memory.document_store import (
    PipelineSource,
    current_pipeline_version,
    move_pipeline_version,
    other_pipeline_sources,
    sections_to_embed_in,
)
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_LIVE_REREADS",
    "PENDING_VECTORS",
    "RereadPlan",
    "Stages",
    "complete_reembeds",
    "parse_version",
    "plan_rereads",
    "prepare_reembeds",
    "queue_rereads",
    "sweep_copies",
]

#: Re-read jobs alive at once (queued, being read or waiting for the owner): each holds a copy of
#: its original in ``queue/``, so a stage change over many sources never fills the disk.
MAX_LIVE_REREADS: Final = 3
#: What precedes the model in the embedding stage of a source whose sections are being embedded
#: again with a new header (``embedding=pending:<model>``).
PENDING_VECTORS: Final = "pending:"
_EVENT: Final = "document.reread"
_CAMERA: Final = "camera"
_ENDED: Final = frozenset({JobState.REFUSED, JobState.CANCELLED})
_BYTES_PER_MB: Final = 1024 * 1024
_TEMP_PREFIX: Final = ".reread-"
# The name of a re-read's copy in its job's folder: the worker takes any ``original*``, and this one
# tells a copy of ours from a file the owner left, so only ours is ever swept.
_COPY_STEM: Final = f"{ORIGINAL_STEM}-reread"
_KEYS: Final = ("extractor", "chunker", "contextualizer", "embedding")
# The formats a chunker change cut differently, by the chunker that made the change (Plan 0094
# P-4). A chunker not named here counts for every format. An entry names every format cut
# differently since any chunker a stored source may still carry.
_CHUNKER_FORMATS: Final = {"sections-v3": frozenset({"audio", "video"})}


@dataclass(frozen=True)
class Stages:
    """The four stages of a pipeline version, each with the version of its rules."""

    extractor: str
    chunker: str
    contextualizer: str
    embedding: str

    def render(self) -> str:
        """The version string these stages make (the form ``current_pipeline_version`` writes)."""
        values = (self.extractor, self.chunker, self.contextualizer, self.embedding)
        return ";".join(f"{key}={value}" for key, value in zip(_KEYS, values, strict=True))


@dataclass(frozen=True)
class RereadPlan:
    """What each source read by another pipeline version than the current one needs.

    Attributes:
        reembed: Sources whose file is not needed: their sections are embedded again in place, or
            only their version moves.
        reread: Sources that have a kept original and no re-read job alive or ended yet.
        without_original: Sources that need a re-read and have no original: the owner must leave
            the file again (a source with such a job alive is not here).
    """

    reembed: list[int]
    reread: list[int]
    without_original: list[int]


@dataclass(frozen=True)
class _Classified:
    """``RereadPlan`` with the sources themselves, for the queueing."""

    reembed: list[PipelineSource]
    reread: list[PipelineSource]
    without_original: list[PipelineSource]


def parse_version(version: str) -> Stages | None:
    """Split a version into its stages; ``None`` for ``legacy`` or anything unreadable."""
    pairs = [part.partition("=") for part in version.split(";")]
    if [key for key, _eq, _value in pairs] != list(_KEYS):
        return None
    if any(not equals or not value for _key, equals, value in pairs):
        return None
    return Stages(*(value for _key, _eq, value in pairs))


def _current_stages() -> Stages:
    stages = parse_version(current_pipeline_version())
    if stages is None:  # the code's own constant is malformed: a bug to see at once
        raise ValueError("the current pipeline version has no stages")
    return stages


def _needs_the_file(stored: Stages | None, current: Stages, fmt: str) -> bool:
    """Whether a source's sections must come from its file again.

    Always with no stages (``legacy``) or another extractor; with another chunker only when that
    chunker cuts the source's format *fmt* differently (``_CHUNKER_FORMATS``).
    """
    if stored is None or stored.extractor != current.extractor:
        return True
    if stored.chunker == current.chunker:
        return False
    formats = _CHUNKER_FORMATS.get(current.chunker)
    return formats is None or fmt in formats


async def _has_original(sha256: str) -> bool | None:
    """Whether an original is kept for the hash; ``None`` when ``originals/`` cannot be looked at."""
    try:
        return await asyncio.to_thread(find_kept, settings.documents_dir, sha256) is not None
    except OSError:
        return None


async def _classify() -> _Classified:
    """Compare every other-pipeline source stage by stage; each lands in at most one list."""
    sources = await other_pipeline_sources()
    result = _Classified([], [], [])
    if not sources:
        return result
    current = _current_stages()
    alive = await reread_source_ids(LIVE_STATES)
    ended = await reread_source_ids(_ENDED, pipeline_version=current_pipeline_version())
    unknown = 0
    for source in sources:
        if not _needs_the_file(parse_version(source.version), current, source.format):
            result.reembed.append(source)
        elif source.format == _CAMERA or source.id in alive:
            continue  # a capture was never a file; a job alive already holds the bytes
        elif (kept := await _has_original(source.file_sha256)) is None:
            unknown += 1
        elif not kept:
            result.without_original.append(source)
        elif source.id not in ended:
            result.reread.append(source)
    if unknown:
        logger.warning(
            "Re-read plan: the originals folder could not be looked at for %d source(s)",
            unknown,
            extra={"event": _EVENT, "outcome": "originals_unreadable", "count": unknown},
        )
    return result


async def _to_reembed() -> list[tuple[PipelineSource, Stages]]:
    """The sources whose file is not needed, with their stages; ``originals/`` is not looked at."""
    current = _current_stages()
    return [
        (source, stored)
        for source in await other_pipeline_sources()
        if (stored := parse_version(source.version)) is not None
        and not _needs_the_file(stored, current, source.format)
    ]


async def plan_rereads() -> RereadPlan:
    """Tell which sources need a re-embedding, a re-read from their original, or their file again."""
    classified = await _classify()
    return RereadPlan(
        reembed=[source.id for source in classified.reembed],
        reread=[source.id for source in classified.reread],
        without_original=[source.id for source in classified.without_original],
    )


# --- re-embedding in place -----------------------------------------------------------------------


async def prepare_reembeds() -> int:
    """Make the backfill embed again the sections of every source whose header changed.

    A source whose vectors are the configured model's and whose contextualizer differs is
    prepared: its sections forget their model (they are then picked up by the backfill) and its
    version takes the new contextualizer with ``pending:<model>`` as embedding stage. One already
    pending for the same header and model is left alone (that would undo the progress a crash left).
    One pending for **another** model gets that model's name back on the sections not embedded
    yet, so the search's guard counts them and never compares two embedding spaces; from there it is
    a plain model change, which needs no preparation.

    Returns:
        How many sources were prepared.
    """
    current = _current_stages()
    pending = f"{PENDING_VECTORS}{current.embedding}"
    prepared = 0
    for source, stored in await _to_reembed():
        if stored.embedding.startswith(PENDING_VECTORS) and stored.embedding != pending:
            old_model = stored.embedding.removeprefix(PENDING_VECTORS)
            await move_pipeline_version(
                source.id,
                expected=source.version,
                new=replace(stored, embedding=old_model).render(),
                unnamed_model=old_model,
            )
            continue
        if (
            stored.embedding not in (current.embedding, pending)
            or stored.contextualizer == current.contextualizer
        ):
            continue
        marked = replace(stored, contextualizer=current.contextualizer, embedding=pending)
        if await move_pipeline_version(
            source.id, expected=source.version, new=marked.render(), clear_models=True
        ):
            prepared += 1
    if prepared:
        logger.info(
            "Re-embedding prepared for %d source(s)",
            prepared,
            extra={"event": _EVENT, "outcome": "prepared", "count": prepared},
        )
    return prepared


async def complete_reembeds() -> int:
    """Set the current version on every re-embedding source whose sections are all done.

    Returns:
        How many sources were completed.
    """
    completed = 0
    for source, _stored in await _to_reembed():
        if await sections_to_embed_in(source.id):
            continue
        if await move_pipeline_version(
            source.id, expected=source.version, new=current_pipeline_version()
        ):
            completed += 1
    if completed:
        logger.info(
            "Re-embedding completed for %d source(s)",
            completed,
            extra={"event": _EVENT, "outcome": "completed", "count": completed},
        )
    return completed


# --- a re-read from the kept original ------------------------------------------------------------


def _room_for(size: int) -> bool:
    """Whether the copy leaves ``DOCUMENT_QUEUE_MIN_FREE_MB`` free on the documents' disk."""
    free = shutil.disk_usage(settings.documents_dir).free
    return free - size >= settings.document_queue_min_free_mb * _BYTES_PER_MB


def _copy_beside_the_queue(kept: Path, sha256: str) -> Path:
    """Copy a kept original to a temporary name in ``queue/`` and check it holds the hash.

    Never touches the original. A leftover of a crash under the same name is replaced; the
    temporary is created with an exclusive open, so what takes its name after that is never written
    through (the intake's H-3).

    Raises:
        OriginalChangedError: If the copy does not hold the hash (the kept file changed).
        OSError: If the copy fails (a full disk, a link where the folder should be, an entry that
            took the temporary's name).
    """
    queue = settings.documents_dir / QUEUE_DIR
    files.plain_dir_or_absent(queue)
    queue.mkdir(parents=True, exist_ok=True)
    temporary = queue / f"{_TEMP_PREFIX}{sha256}"
    if not files.discard_staged(queue, temporary):
        raise OSError("a stale temporary copy could not be removed")
    holds = False
    try:
        with kept.open("rb") as reading, temporary.open("xb") as writing:
            shutil.copyfileobj(reading, writing)
        holds = files.sha256_of(temporary) == sha256
    finally:
        if not holds:  # a failed, cut-short or changed copy leaves no half file
            files.discard_staged(queue, temporary)
    if not holds:
        raise OriginalChangedError
    return temporary


def _place_copy(temporary: Path, job_id: int, suffix: str) -> None:
    """Move the checked copy to ``queue/<job_id>/original<suffix>``, the name the worker looks for.

    Raises:
        NotPlainFolderError: If the job's folder is, or became after the check, a link, a junction
            or a file (``mkdir`` accepts a link to a folder, so it is looked at again).
        OSError: If the folder or the move fails.
    """
    queue = settings.documents_dir / QUEUE_DIR
    folder = queue / str(job_id)
    files.plain_dir_or_absent(folder)
    folder.mkdir(exist_ok=True)
    if not files.is_plain_dir(folder):
        raise files.NotPlainFolderError("the job folder is not a real folder")
    temporary.replace(folder / f"{_COPY_STEM}{suffix}")


async def _queue_one(source: PipelineSource) -> bool:
    """Queue the re-read of one source from a copy of its original; whether a job was made.

    A failure of ours (a full disk, a copy that does not hold the hash) queues nothing and ends
    nothing: the source is tried again at the next planning.
    """
    try:
        kept = await asyncio.to_thread(find_kept, settings.documents_dir, source.file_sha256)
        if kept is None:
            return False
        rule = rule_for(kept)
        if not await asyncio.to_thread(_room_for, kept.stat().st_size):
            return False
        temporary = await asyncio.to_thread(_copy_beside_the_queue, kept, source.file_sha256)
    except (DocumentRefusedError, OSError, OriginalChangedError) as exc:
        logger.warning(
            "Re-read not queued (%s)",
            type(exc).__name__,
            extra={"event": _EVENT, "outcome": "copy_failed", "source_id": source.id},
        )
        return False
    new = NewJob(
        file_sha256=source.file_sha256,
        file_name=kept.name,  # the hash and a closed suffix: nothing of the owner's own name
        format=rule.stored,
        lane=Lane.HEAVY,
        suggested_level=source.level,
        units_total=0,
        replaces_source_id=source.id,
        pipeline_version=current_pipeline_version(),
    )
    try:
        # The copy is placed inside the row's transaction: a failure or a crash here rolls the row
        # back, so no job stands without its file and the source is planned again.
        async with db.transaction() as conn:
            job_id = await insert_job(conn, new)
            await asyncio.to_thread(_place_copy, temporary, job_id, kept.suffix.lower())
    except DocumentJobExistsError:  # a job alive holds these bytes (the file was dropped meanwhile)
        files.discard_staged(temporary.parent, temporary)
        return False
    except OSError as exc:
        await sweep_copies()
        logger.warning(
            "Re-read not placed (%s)",
            type(exc).__name__,
            extra={"event": _EVENT, "outcome": "place_failed", "source_id": source.id},
        )
        return False
    logger.info(
        "Re-read queued",
        extra={"event": _EVENT, "outcome": "queued", "source_id": source.id, "job_id": job_id},
    )
    return True


def _copies_left(queue: Path) -> tuple[list[Path], dict[int, Path]]:
    """The temporary copies in ``queue/``, and the job folders holding nothing but a copy of ours."""
    if not files.plain_dir_or_absent(queue):
        return [], {}
    temporaries: list[Path] = []
    folders: dict[int, Path] = {}
    for entry in queue.iterdir():
        if entry.name.startswith(_TEMP_PREFIX):
            temporaries.append(entry)
        elif (
            entry.name.isascii()
            and entry.name.isdecimal()
            and files.is_plain_dir(entry)
            and all(child.name.startswith(_COPY_STEM) for child in entry.iterdir())
        ):
            folders[int(entry.name)] = entry
    return temporaries, folders


async def _without_a_job(job_ids: Collection[int]) -> set[int]:
    """Which of *job_ids* have no job row at all."""
    cursor = await db.get_conn().execute("SELECT id FROM document_jobs")
    known = {int(row[0]) for row in await cursor.fetchall()}
    await cursor.close()
    return set(job_ids) - known


async def sweep_copies() -> int:
    """Delete the copies a crash or a failure left in ``queue/``; return how many.

    They are the bytes of an owner's document: one left behind would outlive its deletion. A
    temporary copy always goes; a job's folder goes only when no job has its id and it holds
    nothing but a copy made here, never a file the owner left. The worker calls it at start-up and
    before each planning, in its one loop, so no copy is being made meanwhile.

    Raises:
        OSError: If ``queue/`` is not a plain folder or cannot be listed.
    """
    queue = settings.documents_dir / QUEUE_DIR
    temporaries, folders = await asyncio.to_thread(_copies_left, queue)
    swept = 0
    for temporary in temporaries:
        swept += await asyncio.to_thread(files.discard_staged, queue, temporary)
    for job_id in await _without_a_job(folders):
        swept += await asyncio.to_thread(files.discard_job_folder, queue, folders[job_id])
    if swept:
        logger.info(
            "Re-read copies swept: %d",
            swept,
            extra={"event": _EVENT, "outcome": "swept", "count": swept},
        )
    return swept


async def queue_rereads() -> int:
    """Queue the re-reads of the sources with a kept original, a few at a time.

    At most ``MAX_LIVE_REREADS`` re-read jobs are alive at once, so a stage change over many
    sources does not fill the disk with copies, and each copy needs ``DOCUMENT_QUEUE_MIN_FREE_MB``
    of free disk left. Every job is in the heavy lane (it is read in the night window) and waits for
    the owner (D-23); nothing is replaced unattended.

    Returns:
        How many jobs were queued.
    """
    await sweep_copies()
    room = MAX_LIVE_REREADS - len(await reread_source_ids(LIVE_STATES))
    queued = 0
    for source in (await _classify()).reread:
        if queued >= room:
            break
        queued += await _queue_one(source)
    return queued
