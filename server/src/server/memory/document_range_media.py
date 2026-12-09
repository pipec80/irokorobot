"""A recording read in minute windows by the queue's worker (Plan 0093 Task 6, ADR 0043 decision 8).

``read_recording_range`` is ``document_range.read_range`` for audio and video: the same isolated
child (``document_extract``'s ``--first K --count N`` mode), which here only decodes the container
(its units are minutes of raw PCM, 16 kHz, mono, int16, in base64, never Whisper), and then the
server's own Whisper, injected as ``transcribe``, hears each window while nobody is talking.

The two halves are kept apart on purpose: the child's deadline per unit would otherwise run while a
window is being transcribed (tens of seconds on a CPU), and a window decoded in a few seconds is not
worth a child that waits for the model. The batch is decoded first (the child exits), then heard
one window at a time, each only while the server is idle. This module never imports the speech
module (ADR 0031 decision 11): the worker passes ``transcribe``. Nothing here logs a text, a title
or a path.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final

from server.memory.document_extract import MINUTES, clean_text
from server.memory.document_gate import (
    UNREADABLE,
    DocumentRefusedError,
    FormatRule,
    check_file,
)
from server.memory.document_media import SAMPLE_WIDTH, WINDOW_BYTES, wav_bytes
from server.memory.document_range import RangeOutcome, UnitSink, check_range, read_in_child

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

__all__ = ["MAX_WINDOW_BYTES", "Idle", "Transcribe", "read_recording_range"]

#: The most bytes one recording window may take on the child's stdout: a full minute is 1,920,000
#: bytes of PCM, 2,560,000 in base64 and about 60 more in its JSON; this leaves 1.5 % of margin.
#: A batch's windows must together stay within ``MAX_CHILD_OUTPUT`` (64 MB): the largest batch
#: (``DOCUMENT_QUEUE_BATCH_MINUTES``, at most 20) takes 51 MB of it.
MAX_WINDOW_BYTES: Final = 2_600_000

#: The server's own Whisper for one window: WAV bytes (16 kHz, mono, int16) to its text, ``""``
#: when nothing was heard. Injected, so this package never imports the speech module.
type Transcribe = Callable[[bytes], Awaitable[str]]
#: Whether the server is idle right now (no request in flight, the quiet period over).
type Idle = Callable[[], bool]


@dataclass
class _Windows:
    """The sink of a recording's child: the PCM windows it hands over, held until they are heard.

    A window is kept in memory only (never on disk), is released as soon as it is taken to be
    heard, and the list is cleared when the batch ends. Its repr never shows the audio.
    """

    pcm: list[bytes] = field(default_factory=list, repr=False)

    async def __call__(self, _index: int, text: str, confidence: float | None) -> None:
        """Keep one window: its text is the minute's PCM — 16 kHz, mono, int16 — in base64.

        Args:
            text: The window as the child wrote it: raw PCM (no WAV header), 16 kHz, mono, int16,
                base64-encoded.
            confidence: Must be ``None``: a window has no OCR score.

        Raises:
            DocumentRefusedError: ``UNREADABLE`` for a window that has a confidence, is not strict
                base64, is empty, is longer than a minute or is not a whole number of samples.
        """
        try:
            pcm = base64.b64decode(text, validate=True)
        except ValueError as exc:  # binascii.Error is one
            raise DocumentRefusedError(UNREADABLE) from exc
        if confidence is not None or not 0 < len(pcm) <= WINDOW_BYTES or len(pcm) % SAMPLE_WIDTH:
            raise DocumentRefusedError(UNREADABLE)
        self.pcm.append(pcm)

    def take(self, offset: int) -> bytes:
        """The window at *offset*, which is released from the list.

        Args:
            offset: The window's place in this batch, from zero.

        Returns:
            The window as raw PCM — 16 kHz, mono, int16, no WAV header — at most a minute long.
        """
        pcm, self.pcm[offset] = self.pcm[offset], b""
        return pcm


async def _hear(
    windows: _Windows,
    first: int,
    count: int,
    estimate: int,
    *,
    transcribe: Transcribe,
    on_unit: UnitSink,
    cancel: asyncio.Event,
    idle: Idle,
) -> RangeOutcome:
    """Transcribe the decoded windows in order, each only while idle, and stage each text.

    Audio contract: each window is wrapped as a WAV — 16 kHz, mono, int16 — for *transcribe*.

    The total this reports is set here and nowhere else (the child's own figure is only the
    *estimate* it comes in as): never below what the batch reached, and never above the declared
    length while that holds, so a recording whose length is known does not change it. The end of
    the recording is proven only by a batch that ends short of its *count*; a full one reports
    ``end_unproven`` and the worker does not finish the job on it, even when it has reached the
    estimate (the declared length may be short).

    Raises:
        Exception: Whatever *transcribe* or *on_unit* raises; the units already staged stay.
    """
    decoded, heard, stopped = len(windows.pcm), 0, False

    def turn() -> bool:
        # The gate's flag flips before the cancel event is set (a task sets it): both are asked.
        return cancel.is_set() or not idle()

    try:
        for offset in range(decoded):
            if turn():
                stopped = True
                break
            text = await transcribe(wav_bytes(windows.take(offset)))
            if turn():  # a turn began during the window: its text is dropped, read again later
                stopped = True
                break
            await on_unit(first + offset, clean_text(text).strip(), None)
            heard += 1
    finally:
        windows.pcm.clear()
    reached = first + decoded
    proven = decoded < count
    return RangeOutcome(
        units_total=reached if proven else max(estimate, reached),
        units_read=heard,
        cancelled=stopped,
        end_unproven=not proven,
    )


async def read_recording_range(
    path: Path,
    rule: FormatRule,
    first: int,
    count: int,
    *,
    transcribe: Transcribe,
    on_unit: UnitSink,
    cancel: asyncio.Event,
    idle: Idle,
) -> RangeOutcome:
    """Read the minutes *first* to *first + count - 1* of a recording: decode, then hear each.

    The child (``document_media.media_windows``) only decodes the container, with the same
    allowlisted demuxer and refusals as ``docs add``, and the server's own Whisper (*transcribe*)
    hears each window (WAV — 16 kHz, mono, int16) only while *idle* says nobody is talking; it is
    asked again after each window, whose text is dropped if a turn began meanwhile. A
    minute with no speech is staged as an empty unit, so a resume counts it. ``cancel.set()`` kills
    the child within ``document_range``'s kill wait; set while a window is being heard, it drops
    that window's text and stops the batch, and the window is read again later (the units already
    staged stay). A failed or cancelled decode hears nothing. Nothing of a window outlives its unit.

    ``RangeOutcome.units_total`` is the exact length once the batch ends short of its *count* (the
    end of the recording was seen); before that it is the declared length, never below what was
    read. A batch that did not see the end has ``end_unproven`` set: the worker finishes a job only
    on a batch that found the end. A recording whose audio is all silence is the worker's to refuse
    (``NO_SPEECH``), after the last window.

    Args:
        path: The file, as the worker queued it.
        rule: Its rule (``document_gate.rule_for``), a recording's.
        first: The first minute, from zero.
        count: How many minutes to read, at least one.
        transcribe: Awaited with each window's WAV; returns its text.
        on_unit: Awaited with each heard minute's index, cleaned text and ``None``.
        cancel: Set to stop the batch at once.
        idle: Asked before each window; ``False`` stops the batch there (``cancelled``).

    Returns:
        What the batch did (``RangeOutcome``); a refusal is in it, not raised.

    Raises:
        ValueError: *first* is below zero, *count* is not above zero, or *rule* is not a
            recording's.
        Exception: What *transcribe* raises (a failure of the machine, not of the file): the
            worker leaves the job as it is and tries again.
    """
    if rule.stored not in MINUTES:
        raise ValueError("only a recording is read by minute windows")
    check_range(first, count)
    if cancel.is_set():
        return RangeOutcome(cancelled=True)
    try:
        await asyncio.to_thread(check_file, path, rule)
    except DocumentRefusedError as exc:
        return RangeOutcome(refusal=exc.reason)
    windows = _Windows()
    decoded = await read_in_child(
        path, rule, (first, count), windows, cancel, window_bytes=MAX_WINDOW_BYTES
    )
    if decoded.refusal is not None or decoded.cancelled or decoded.unavailable:
        windows.pcm.clear()
        return replace(decoded, units_read=0, ocr_units=0)
    return await _hear(
        windows,
        first,
        count,
        decoded.units_total,
        transcribe=transcribe,
        on_unit=on_unit,
        cancel=cancel,
        idle=idle,
    )
