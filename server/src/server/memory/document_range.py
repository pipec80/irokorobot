"""A range of a document's units, read off the event loop and cancellable (Plan 0093, ADR 0043 decision 8).

The queue's worker reads a queued file in batches of ten pages inside the running server, each
unit staged as it arrives, and must stop the moment a voice turn starts. ``read_range`` is that
reader: the same isolated child as ``document_extract`` (its ``--first K --count N`` mode, which
writes each unit to stdout as soon as it is read), started with ``asyncio.create_subprocess_exec``
below normal priority and followed without ever holding the loop: both pipes are read in bounded
chunks, filtered at the byte level, with the decoding of a unit done in a thread. The deadline per
unit (longer by ``settings.document_child_start_s`` until the child reports its first unit read,
which a batch starting at unit N reaches at its first page just as a whole file does) and the
memory cap are the whole-file reader's (``ChildWatch``, ``document_extract._child_command``); the
child's side of the protocol, and its entry point, stay in ``document_extract``, which this module imports
and which never imports it. Nothing here logs a text, a title or a path.

This module reads pages. A recording's minute windows are read through the same child by
``document_range_media``, which imports ``read_in_child`` from here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import logging
import secrets
import subprocess
import sys
from typing import TYPE_CHECKING, Final

from server.memory import document_extract
from server.memory.document_extract import (
    CONFIDENCE_KEY,
    INDEX_KEY,
    MAX_CHILD_OUTPUT,
    MINUTES,
    OCR_KEY,
    READ_CHUNK,
    TEXT_KEY,
    TOKEN_BYTES,
    TOO_HEAVY,
    UNIT_WORD,
    ChildRun,
    ChildWatch,
    clean_text,
    exit_refusal,
    read_page,
    read_utf8,
)
from server.memory.document_gate import (
    TOO_SLOW,
    UNREADABLE,
    DocumentRefusedError,
    FormatRule,
    check_file,
)
from server.memory.document_scanned import page_range
from server.memory.document_sections import max_sections

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "MAX_PAGE_BYTES",
    "MIN_UNITS_PROJECTED",
    "RangeOutcome",
    "UnitSink",
    "check_range",
    "projected_too_many_sections",
    "read_in_child",
    "read_range",
]

logger = logging.getLogger(__name__)

#: The most bytes one PDF page may take on the child's stdout (its unit line, JSON-escaped). A page
#: of dense print holds 30,000 characters at the most and each takes at most six bytes escaped
#: (``\uXXXX``), 180 KB; 4 MB leaves twenty times that and still bounds what a forged unit makes
#: the parent buffer and decode. A format without pages sends its whole text as one unit, which
#: keeps the whole-file reader's cap (``MAX_CHILD_OUTPUT``).
MAX_PAGE_BYTES: Final = 4_000_000
#: A document is not projected over its section cap before this many units are read: three
#: batches of ten. The front matter of a long book (a table of contents, an index) is denser in
#: sections than its body, and projecting from one batch would refuse a document that fits.
MIN_UNITS_PROJECTED: Final = 30
# What stdout may carry that is not a unit (the real child writes nothing else there), and the
# protocol lines of stderr (a few dozen bytes per page at most): past it the child is a flood and
# the batch is refused. Stderr's own noise has no cap: a parser logs a warning for each object it
# repairs, tens of thousands for a damaged scan, and a readable document is never refused for
# them. Nothing of it is kept (only the token's lines are taken out of the stream as they pass,
# so memory stays bounded), and the stall deadline (its first window with the child's start
# allowance) and the kill bound a child that never stops. A
# protocol line over ``_MAX_PROTOCOL_LINE`` is not one (``refused <reason>`` is the longest).
_MAX_SIDE_BYTES: Final = 1_000_000
_MAX_PROTOCOL_LINE: Final = 4096
# A range's child runs below normal priority, so a voice turn is never slowed by a page's OCR: the
# parent sets the Windows class when it starts the child; elsewhere the child nices itself.
if sys.platform == "win32":
    _CREATION_FLAGS: Final = subprocess.BELOW_NORMAL_PRIORITY_CLASS
else:
    _CREATION_FLAGS: Final = 0
# The longest a killed child is waited for, and so the longest a cancel takes to return.
_KILL_WAIT_S: Final = 5.0
# A unit that failed (its deadline, a crash, a page too heavy) names the unit; a refusal of the
# file (a link, no text, a format) does not.
_UNIT_FAILURES: Final = frozenset({TOO_SLOW, UNREADABLE, TOO_HEAVY})
# What a broken pipe raises when the child dies under a read; the rest of the pipe is lost, not news.
_PIPE_ERRORS: Final = (ConnectionResetError, BrokenPipeError)

#: Handed each unit of a batch: its index from zero, its cleaned text, and the lowest OCR line
#: score of it (``None`` where no OCR read it). The reader awaits it before it hands over the next
#: unit, and the child's deadline for the next unit runs meanwhile, so a handler stages a row and
#: returns; it never does slow work.
type UnitSink = Callable[[int, str, float | None], Awaitable[None]]


@dataclass(frozen=True)
class RangeOutcome:
    """What one batch of ``read_range`` did. It never holds a text: the units went to the sink.

    Attributes:
        units_total: The pages of the document (1 for a format without pages); 0 when the child
            was stopped before it counted them.
        units_read: The units handed over in this batch.
        ocr_units: Of those, the units the OCR path read (a rendered scan page; a photograph).
        failed_unit: The unit the run ended on when its deadline, a crash, a malformed unit or its
            memory cap ended it, once the pages were counted: always a unit of the requested
            batch (none when the batch was handed over whole and the child failed after it);
            ``None`` for a refusal of the file itself or a failure before the pages were counted
            (see ``read_range``).
        refusal: A closed reason (``document_gate.CLOSED_REASONS`` or ``TOO_HEAVY``): the batch
            gave up and the worker decides what the job does with it.
        cancelled: The batch was stopped by its cancel event; the units already handed over stay.
        unavailable: The child could not be started (the machine had no room for a process): the
            failure is the machine's, not the file's, so there is no refusal and no unit; the
            worker leaves the job as it is and tries again.
        end_unproven: A recording's batch was full, so it did not see the end of the recording
            (``units_total`` is the declared length, which may be short): the worker does not
            finish the job on it. Always ``False`` for pages, whose total the child counts.
    """

    units_total: int = 0
    units_read: int = 0
    ocr_units: int = 0
    failed_unit: int | None = None
    refusal: str | None = None
    cancelled: bool = False
    unavailable: bool = False
    end_unproven: bool = False


def projected_too_many_sections(
    *, sections_so_far: int, units_done: int, units_total: int, stored: str
) -> bool:
    """Whether a document read so far, kept at the same pace, ends above its section cap.

    The queue's worker asks after each batch (Plan 0093 D-4), so a document that cannot fit is
    refused after its first batches, not after the last page. Nothing is projected before
    ``MIN_UNITS_PROJECTED`` units are read (or the whole document, if it is shorter): by then
    the count is the real one or close to it.

    Args:
        sections_so_far: The sections the units read so far cut into.
        units_done: How many units that is.
        units_total: The units of the document.
        stored: The stored format (it sets the cap, ``document_sections.max_sections``).

    Returns:
        ``True`` when ``sections_so_far / units_done * units_total`` is above the cap; a
        projection that lands exactly on it is allowed.
    """
    if units_done <= 0 or units_done < min(MIN_UNITS_PROJECTED, units_total):
        return False
    return sections_so_far * units_total > max_sections(stored) * units_done


class _LineFilter:
    """The lines of a byte stream that start with a prefix; everything else is only counted.

    A chunk is split at the byte level, so a flood of lines the protocol does not own costs one
    split and one comprehension, never a decode or a call per line. Memory and work are linear in
    what is fed: a line that cannot become a protocol line is let go as soon as its start shows it
    (what remains of it, in later chunks, is junk too), and one that starts with the prefix is held
    in a buffer that only the newly fed bytes are added to, until its end.

    Raises (from ``feed`` and ``finish``):
        DocumentRefusedError: ``UNREADABLE`` when a protocol line is over ``max_line`` bytes, the
            junk adds up to more than ``max_noise`` (``None``: junk is never refused), or the
            protocol lines add up to more than ``max_kept``.
    """

    def __init__(
        self, prefix: bytes, *, max_line: int, max_noise: int | None, max_kept: int
    ) -> None:
        self._prefix = prefix
        self._max_line = max_line
        self._max_noise = max_noise
        self._max_kept = max_kept
        self._held: bytearray | None = None  # the start of a protocol line not yet ended
        self._mid_junk = False  # inside a line that is not one, which ends at the next break
        self._noise = 0
        self._kept = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        """The protocol lines (without their newline) the chunk completes."""
        *whole, tail = chunk.split(b"\n")
        kept: list[bytes] = []
        if whole:
            whole = self._end_open_line(whole, kept)
            kept.extend(line for line in whole if line.startswith(self._prefix))
            kept_bytes = sum(len(line) + 1 for line in whole if line.startswith(self._prefix))
            self._noise += sum(map(len, whole)) + len(whole) - kept_bytes
            self._kept += kept_bytes
            self._start_line(tail)
        elif self._held is not None:
            self._held += tail
            self._check_held()
        elif self._mid_junk:
            self._noise += len(tail)
        else:
            self._start_line(tail)
        return self._checked(kept)

    def finish(self) -> list[bytes]:
        """The protocol line that the end of the stream completes (a last line with no newline)."""
        kept: list[bytes] = []
        self._keep(kept)
        self._mid_junk = False
        return self._checked(kept)

    def _keep(self, kept: list[bytes]) -> None:
        """Close the held line: a protocol line if it is whole with its prefix, else junk."""
        held, self._held = self._held, None
        if held is None:
            return
        if held.startswith(self._prefix):
            kept.append(bytes(held))
            self._kept += len(held) + 1
        else:
            self._noise += len(held) + 1

    def _end_open_line(self, whole: list[bytes], kept: list[bytes]) -> list[bytes]:
        """Close the line a previous chunk left open with the first part of this one."""
        if self._held is not None:
            self._held += whole[0]
            self._keep(kept)
            return whole[1:]
        if self._mid_junk:
            self._noise += len(whole[0]) + 1
            self._mid_junk = False
            return whole[1:]
        return whole

    def _start_line(self, tail: bytes) -> None:
        """Take the unfinished last part of a chunk, which starts a line, as held or as junk."""
        self._held = None
        if not tail:
            return
        self._held = bytearray(tail)
        self._check_held()

    def _check_held(self) -> None:
        """Let the held line go as junk when its start is not the prefix; refuse it when too long."""
        held = self._held
        assert held is not None  # noqa: S101 - only called with a line held
        if not self._prefix.startswith(bytes(held[: len(self._prefix)])):
            self._noise += len(held)
            self._held, self._mid_junk = None, True

    def _checked(self, kept: list[bytes]) -> list[bytes]:
        too_long = self._held is not None and len(self._held) > self._max_line
        too_long = too_long or any(len(line) > self._max_line for line in kept)
        too_much = self._max_noise is not None and self._noise > self._max_noise
        if too_long or too_much or self._kept > self._max_kept:
            raise DocumentRefusedError(UNREADABLE)
        return kept


async def _read_chunk(stream: asyncio.StreamReader) -> bytes:
    """The next bounded chunk of a pipe (empty at its end); a failed pipe is a refusal.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` when the pipe raises an ``OSError``.
    """
    try:
        return await stream.read(READ_CHUNK)
    except OSError as exc:
        logger.warning("A document child's pipe failed (%s)", type(exc).__name__)
        raise DocumentRefusedError(UNREADABLE) from exc


async def _follow_stderr(stream: asyncio.StreamReader, watch: ChildWatch, token: str) -> None:
    """Feed the child's protocol lines on stderr to *watch* until it ends; its deadline holds.

    The pipe is read a chunk at a time and the loop yields after each, so a child that floods it
    never holds the loop, and the deadline is looked at once for each chunk.

    Raises:
        DocumentRefusedError: ``TOO_SLOW`` at the deadline or for a report that cannot be true;
            ``UNREADABLE`` for a flood.
    """
    lines = _LineFilter(
        f"{token} ".encode(),
        max_line=_MAX_PROTOCOL_LINE,
        max_noise=None,  # a parser's warnings are many; the stall deadline bounds a flood
        max_kept=_MAX_SIDE_BYTES,
    )
    while True:
        remaining = watch.remaining()
        if remaining <= 0:
            raise DocumentRefusedError(TOO_SLOW)
        try:
            chunk = await asyncio.wait_for(_read_chunk(stream), remaining)
        except TimeoutError:
            continue  # the deadline is looked at again, at the top
        for line in lines.feed(chunk) if chunk else lines.finish():
            watch.hear(line.decode("utf-8", errors="replace").strip())
        if not chunk:
            return
        await asyncio.sleep(0)


def _unit_of(
    payload: bytes, *, first: int, count: int, expected: int, total: int | None, clean: bool = True
) -> tuple[int, str, float | None, bool]:
    """A unit from the child's JSON: ``(index, text, confidence, went through the OCR)``.

    The child is never trusted: exactly the four keys, the right types, a confidence from 0 to 1,
    and the index the batch is up to (the child reads in order, so none is skipped nor repeated),
    inside the range and the pages it counted. It runs in a thread: a big unit is parsed and
    cleaned there, not on the loop. With ``clean=False`` the text is kept as it came (a recording
    window's base64, which is no text to clean).

    Raises:
        DocumentRefusedError: ``UNREADABLE`` for anything else.
    """
    try:
        entry = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not isinstance(entry, dict) or entry.keys() != {
        INDEX_KEY,
        TEXT_KEY,
        CONFIDENCE_KEY,
        OCR_KEY,
    }:
        raise DocumentRefusedError(UNREADABLE)
    index, ocr = entry[INDEX_KEY], entry[OCR_KEY]
    page = read_page({key: entry[key] for key in (TEXT_KEY, CONFIDENCE_KEY)})
    if page is None or type(index) is not int or type(ocr) is not bool or index != expected:
        raise DocumentRefusedError(UNREADABLE)
    if not first <= index < first + count or (total is not None and index >= total):
        raise DocumentRefusedError(UNREADABLE)
    text = clean_text(page[0]).strip() if clean else page[0]
    return index, text, page[1], ocr


@dataclass
class _UnitFeed:
    """What a range's child wrote on stdout, handed to the sink one unit at a time, in order."""

    token: str
    first: int
    count: int
    max_unit_bytes: int
    sink: UnitSink
    cancel: asyncio.Event
    run: ChildRun
    read: int = 0
    ocr: int = 0
    last: int | None = None
    closed: bool = False
    #: The units are a recording's windows: their text is base64 audio (never cleaned) and the
    #: total the child reported is an estimate (a window past it is still a window).
    recording: bool = False

    def _stopped(self) -> bool:
        return self.closed or self.cancel.is_set()

    async def take(self, stream: asyncio.StreamReader) -> None:
        """Hand over each ``<token> unit`` line until the stream ends or the batch is stopped.

        The pipe is read a chunk at a time and the loop yields after each. A unit over
        ``max_unit_bytes``, more than ``MAX_CHILD_OUTPUT`` of units in all, a flood of lines that
        are not units (a parser library's own output, which is ignored up to ``_MAX_SIDE_BYTES``)
        or a unit that is not what the protocol says is a refusal, not a crash.

        Raises:
            DocumentRefusedError: ``UNREADABLE`` for any of those.
        """
        prefix = f"{self.token} {UNIT_WORD} ".encode()
        lines = _LineFilter(
            prefix,
            max_line=len(prefix) + self.max_unit_bytes,
            max_noise=_MAX_SIDE_BYTES,
            max_kept=MAX_CHILD_OUTPUT,
        )
        while True:
            chunk = await _read_chunk(stream)
            for line in lines.feed(chunk) if chunk else lines.finish():
                if self._stopped():
                    return
                await self._hand_over(line[len(prefix) :])
            if not chunk or self._stopped():
                return
            await asyncio.sleep(0)

    async def _hand_over(self, payload: bytes) -> None:
        """Check one unit (in a thread) and give it to the sink unless the batch was stopped."""
        expected = self.first if self.last is None else self.last + 1
        index, text, confidence, ocr = await asyncio.to_thread(
            _unit_of,
            payload,
            first=self.first,
            count=self.count,
            expected=expected,
            total=None if self.recording else self.run.total,
            clean=not self.recording,
        )
        if self._stopped():
            return
        await self.sink(index, text, confidence)
        self.read, self.last = self.read + 1, index
        self.ocr += ocr


async def _until_done(readers: set[asyncio.Task[None]], stop: asyncio.Task[bool]) -> bool:
    """Wait for every reader to end (``False``) or for *stop* (``True``); a failed reader raises."""
    pending: set[asyncio.Task[object]] = {*readers, stop}
    while pending - {stop}:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if stop in done:
            return True
        for task in done:
            task.result()
    return False


async def _discard(stream: asyncio.StreamReader | None) -> None:
    """Read a stream to its end, keeping nothing; a pipe that broke under the read is the end."""
    try:
        while stream is not None and await stream.read(READ_CHUNK):
            pass
    except _PIPE_ERRORS as exc:
        logger.debug("A document child's pipe broke while it was emptied (%s)", type(exc).__name__)


async def _end(child: asyncio.subprocess.Process, readers: set[asyncio.Task[None]]) -> None:
    """Make sure the child is dead and its readers and pipes are done, within bounded waits.

    The child is killed. The readers then get to the end of their pipes (a unit being handed
    over is finished, never cut by a cancel) and a reader that still has not ended is cancelled.
    The pipes are emptied while the child is waited for: a transport left paused by a reader that
    stopped early would otherwise keep the wait from ever ending, and one left open warns when it
    is collected.
    """
    if child.returncode is None:
        try:
            child.kill()
        except ProcessLookupError:
            logger.debug("The document child had already ended when it was killed")
    _done, stragglers = await asyncio.wait(readers, timeout=_KILL_WAIT_S)
    for task in stragglers:
        task.cancel()
    await asyncio.gather(*readers, return_exceptions=True)  # none is left unretrieved
    try:
        await asyncio.wait_for(
            asyncio.gather(child.wait(), _discard(child.stdout), _discard(child.stderr)),
            _KILL_WAIT_S,
        )
    except TimeoutError:
        logger.warning("A document child did not end within %.0f s of its kill", _KILL_WAIT_S)


async def _supervise(
    child: asyncio.subprocess.Process, watch: ChildWatch, feed: _UnitFeed, cancel: asyncio.Event
) -> bool:
    """Follow a started child until it ends, fails or is cancelled; ``True`` when cancelled.

    Whatever happens the child is dead when this returns or raises (``_end``).

    Raises:
        DocumentRefusedError: The deadline, a report, a flood or a unit that cannot be true.
    """
    assert child.stdout is not None  # noqa: S101 - the child was started with stdout=PIPE
    assert child.stderr is not None  # noqa: S101 - and stderr=PIPE
    readers = {
        asyncio.create_task(feed.take(child.stdout)),
        asyncio.create_task(_follow_stderr(child.stderr, watch, feed.token)),
    }
    stop = asyncio.create_task(cancel.wait())
    try:
        if await _until_done(readers, stop):
            return True
        try:
            await asyncio.wait_for(child.wait(), watch.grace())
        except TimeoutError as exc:
            raise DocumentRefusedError(TOO_SLOW) from exc
        return False
    finally:
        feed.closed = True
        stop.cancel()
        await _end(child, readers)


def _units_expected(rule: FormatRule, first: int, count: int, run: ChildRun) -> int | None:
    """The units a batch that ended well must have handed over, or ``None`` if unknowable.

    A PDF's are the pages of the range that exist (none past the end); a format without pages
    has its one unit. ``None``: a PDF's child ended without ever telling its page count.
    """
    if not rule.per_unit:
        return 1
    return None if run.total is None else len(page_range(first, count, run.total))


async def read_in_child(
    path: Path,
    rule: FormatRule,
    unit_range: tuple[int, int],
    on_unit: UnitSink,
    cancel: asyncio.Event,
    *,
    window_bytes: int | None = None,
) -> RangeOutcome:
    """One batch through the isolated child, started below normal priority.

    Args:
        path: The file.
        rule: Its rule.
        unit_range: The first unit and how many.
        on_unit: Handed each unit as it arrives.
        cancel: Set to kill the child.
        window_bytes: Set only by a recording's reader (``document_range_media``): the units are
            raw audio windows in base64, not pages. Each may take this many bytes on stdout, its
            text is handed over as it came (never cleaned), the child's total is an estimate, and
            a batch shorter than its range is no loss (it met the end of the recording).
    """
    first, count = unit_range
    token = secrets.token_hex(TOKEN_BYTES)
    # The one name the tests replace (the whole-file reader looks it up in the same module).
    command = document_extract._child_command(path, rule.stored, token, unit_range=unit_range)
    try:
        child = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_CREATION_FLAGS,
        )
    except OSError as exc:  # the type and errno only: its message and traceback may name a path
        logger.warning(
            "The document child could not be started (%s, errno %s)", type(exc).__name__, exc.errno
        )
        return RangeOutcome(unavailable=True)
    watch = ChildWatch(rule, token, None)
    recording = window_bytes is not None
    unit_bytes = window_bytes or (MAX_PAGE_BYTES if rule.per_unit else MAX_CHILD_OUTPUT)
    feed = _UnitFeed(
        token, first, count, unit_bytes, on_unit, cancel, watch.run, recording=recording
    )
    cancelled, refusal = False, None
    try:
        cancelled = await _supervise(child, watch, feed, cancel)
        if not cancelled:
            refusal = exit_refusal(child.returncode, watch.run)
            # A recording that ends sooner than its batch is no loss: its end is what the batch
            # found (the declared length is an estimate); only pages are counted against a range.
            missing = not recording and feed.read != _units_expected(rule, first, count, watch.run)
            if refusal is None and missing:
                refusal = UNREADABLE  # a child that ends well with units missing lost pages
    except DocumentRefusedError as exc:
        refusal = exc.reason
    total = (watch.run.total or 0) if rule.per_unit else 1
    failed_unit = None
    if refusal in _UNIT_FAILURES:
        # The unit after the last one handed over, if it is inside this batch and the document:
        # a crash after the batch was handed over whole belongs to no unit of it.
        on = first if feed.last is None else feed.last + 1
        end = first + count if recording else min(first + count, total)
        failed_unit = on if on < end else None
    return RangeOutcome(
        units_total=total,
        units_read=feed.read,
        ocr_units=feed.ocr,
        failed_unit=failed_unit,
        refusal=refusal,
        cancelled=cancelled,
    )


async def _read_text_unit(path: Path, on_unit: UnitSink) -> RangeOutcome:
    """A Markdown or text file's one unit, read in a thread (it is parsed by nothing else)."""
    await on_unit(0, await asyncio.to_thread(read_utf8, path), None)
    return RangeOutcome(units_total=1, units_read=1)


def check_range(first: int, count: int) -> None:
    """Refuse a range that starts below zero or counts nothing (a programming error)."""
    if first < 0 or count <= 0:
        raise ValueError(f"a range starts at 0 or more and counts at least 1: {first}, {count}")


async def read_range(
    path: Path,
    rule: FormatRule,
    first: int,
    count: int,
    *,
    on_unit: UnitSink,
    cancel: asyncio.Event,
) -> RangeOutcome:
    """Read units *first* to *first + count - 1* of a file, off the event loop, cancellable.

    A unit is a PDF page (from its text layer or else by the OCR) or, for every format without
    pages (Markdown, text, CSV, Word, Excel, a photograph), the whole text as the single unit 0.
    The structural checks of the gate run again here, so a file replaced between two batches is
    refused. A format that needs a child is read by the same isolated child as ``extract_text``
    (the same deadline per page and, on Windows, the same memory cap) through
    ``asyncio.create_subprocess_exec``, below normal priority: the server's loop keeps serving
    while it reads. Each unit goes to *on_unit* as it arrives, in order; ``cancel.set()`` kills the
    child within ``_KILL_WAIT_S`` and returns with ``cancelled`` (the units already handed over
    stay). A batch past the last unit reads nothing and is no error; one that reaches it is
    clipped. A batch whose child ends well but hands over fewer units than the range holds is
    refused as unreadable, never accepted short. This reader refuses a recording: its minute
    windows are the server's Whisper's.

    *on_unit* must stage the unit and return: the child's deadline for its next unit runs while it
    is awaited, and a handler that is slow can be charged to the child as ``TOO_SLOW``.

    What the worker does with an outcome. ``refusal is None``: the batch is done (``cancelled``
    or not). ``failed_unit`` set: that one unit failed (its deadline, a crash, a page too heavy,
    a malformed unit); the three strikes in a row on that same unit (``document_jobs.unit_failures``)
    are the worker's, which holds the job's row, and the batch may be tried again until they are
    used up. ``unavailable``: no child could be started; nothing is the file's fault, the worker
    retries later and never refuses the job for it.
    ``refusal`` set with ``failed_unit is None``: the file itself is refused (a link, no text,
    too many pages, a gate reason) or the child failed before it counted the pages (a parser that
    hangs on a crafted file): the job ends with that reason and is not retried.

    Args:
        path: The file, as the worker queued it.
        rule: Its rule (``document_gate.rule_for``).
        first: The first unit, from zero.
        count: How many units to read, at least one.
        on_unit: Awaited with each unit's index, cleaned text and OCR score.
        cancel: Set to stop the batch at once.

    Returns:
        What the batch did (``RangeOutcome``); a refusal is in it, not raised.

    Raises:
        ValueError: *first* is below zero, *count* is not above zero, or *rule* is a recording.
    """
    if rule.stored in MINUTES:
        raise ValueError("a recording is read by minute windows, not by this reader")
    check_range(first, count)
    if cancel.is_set():
        return RangeOutcome(cancelled=True)
    try:
        await asyncio.to_thread(check_file, path, rule)
        if not rule.per_unit and first > 0:  # a whole text has no unit after the first
            return RangeOutcome(units_total=1)
        if not rule.child:
            return await _read_text_unit(path, on_unit)
    except DocumentRefusedError as exc:
        return RangeOutcome(refusal=exc.reason)
    return await read_in_child(path, rule, (first, count), on_unit, cancel)
