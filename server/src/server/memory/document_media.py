"""The text of a voice note or a video: its audio track, heard by Whisper (Plan 0091 Task 7).

Audio contract: WAV · 16 000 Hz · mono · int16. PyAV decodes the audio stream alone (never a
video frame) and resamples it to that contract; the audio is cut into consecutive 60-second
windows, each wrapped as a WAV and given to the server's own Whisper decode (``stt.run_whisper``
with ``stt.decode_options``). Only one window is held in memory, so an hour costs no more than a
minute. This runs in the child process of ``document_extract`` (ADR 0042); a refusal is one of
the closed reasons of ``document_gate``. Nothing here logs a transcript.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import io
import math
from typing import TYPE_CHECKING, Final
import wave

from server.memory.document_gate import (
    NO_SOUND,
    NO_SPEECH,
    NOT_WHAT_IT_SAYS,
    TOO_LONG_RECORDING,
    UNREADABLE,
    DocumentRefusedError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from av.audio.stream import AudioStream
    from av.container import InputContainer

    from server.memory.document_gate import Progress

__all__ = ["media_pages"]

_SAMPLE_RATE: Final = 16_000
_SAMPLE_WIDTH: Final = 2  # int16
_WINDOW_S: Final = 60
_WINDOW_BYTES: Final = _WINDOW_S * _SAMPLE_RATE * _SAMPLE_WIDTH
_SECONDS_PER_MINUTE: Final = 60


@dataclass
class _Heard:
    """The lines Whisper heard, one per 60-second window that held speech."""

    lines: list[str] = field(default_factory=list)


def _declared_seconds(container: InputContainer, stream: AudioStream) -> float | None:
    """The length the file declares, from its container or, failing that, its audio stream.

    Returns:
        Seconds, or ``None`` when the file declares no (or an empty) duration.
    """
    if container.duration:
        return container.duration / 1_000_000  # av.time_base: microseconds
    if stream.duration and stream.time_base:
        return float(stream.duration * stream.time_base)
    return None


def _minutes(seconds: float) -> int:
    """Whole minutes, rounded up, at least one."""
    return max(1, math.ceil(seconds / _SECONDS_PER_MINUTE))


def _wav_bytes(pcm: bytes) -> bytes:
    """Wrap raw PCM as WAV bytes.

    Args:
        pcm: Samples at 16 kHz, mono, int16 (little endian).

    Returns:
        WAV bytes: 16 kHz, mono, int16.
    """
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(_SAMPLE_WIDTH)
        handle.setframerate(_SAMPLE_RATE)
        handle.writeframes(pcm)
    return out.getvalue()


def _pcm_chunks(container: InputContainer, stream: AudioStream) -> Iterator[bytes]:
    """The audio stream's samples as PCM chunks (16 kHz, mono, int16); no video is demuxed."""
    import av  # noqa: PLC0415 - heavy; only the child decodes

    resampler = av.AudioResampler(format="s16", layout="mono", rate=_SAMPLE_RATE)
    for packet in container.demux(stream):
        for frame in packet.decode():
            for resampled in resampler.resample(frame):
                yield resampled.to_ndarray().tobytes()
    for resampled in resampler.resample(None):
        yield resampled.to_ndarray().tobytes()


def _windows(chunks: Iterator[bytes], max_seconds: int) -> Iterator[bytes]:
    """Cut PCM chunks into consecutive 60-second windows; refuse past *max_seconds*.

    Args:
        chunks: Raw PCM samples — 16 kHz, mono, int16 (no WAV header).
        max_seconds: The longest recording read.

    Yields:
        Windows of raw PCM in the same format: 16 kHz, mono, int16.

    Raises:
        DocumentRefusedError: ``TOO_LONG_RECORDING`` as soon as the decoded audio passes the cap
            (the only guard for a file that declares no duration).
    """
    max_bytes = max_seconds * _SAMPLE_RATE * _SAMPLE_WIDTH
    window = bytearray()
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > max_bytes:
            raise DocumentRefusedError(TOO_LONG_RECORDING)
        window += chunk
        while len(window) >= _WINDOW_BYTES:
            yield bytes(window[:_WINDOW_BYTES])
            del window[:_WINDOW_BYTES]
    if window:
        yield bytes(window)
    elif total == 0:
        raise DocumentRefusedError(NO_SOUND)


def _transcribe(windows: Iterator[bytes], total: int, progress: Progress) -> _Heard:
    """Whisper each window, keep the lines that are speech, and report the minutes done.

    Args:
        windows: Raw PCM windows — 16 kHz, mono, int16; each is wrapped as WAV (16 kHz, mono,
            int16) before Whisper sees it.
        total: The recording's minutes.
        progress: Told ``(minutes done, total)`` after each window.
    """
    from server import stt  # noqa: PLC0415 - heavy; only the child transcribes
    from server.settings import settings  # noqa: PLC0415

    # No initial prompt: it describes a conversation with the robot, which a recording is not,
    # and on music or noise Whisper returns it as speech (hardware, 2026-11-30).
    options = replace(stt.decode_options(settings), initial_prompt=None)
    heard = _Heard()
    model = None
    for done, window in enumerate(windows, start=1):
        if model is None:
            model = stt._get_model()
        text = stt.run_whisper(model, _wav_bytes(window), options, None).text.strip()
        if text and not stt.is_known_hallucination(text):
            heard.lines.append(text)
        progress(min(done, total), total)
    return heard


def media_pages(path: Path, *, max_seconds: int = 3600, progress: Progress) -> tuple[str, ...]:
    """Transcribe the audio track of a voice note or a video.

    Args:
        path: An audio or video file that passed the gate (it may be any container PyAV opens).
        max_seconds: The longest recording read; one hour by default.
        progress: Told ``(minutes_done, total_minutes)``; first ``(0, total)`` as soon as the
            length is known (before Whisper loads), then once per window. A file that declares
            no length reports the cap as its total, so the parent's time limit covers the worst
            case.

    Returns:
        One page: one line per 60-second window with speech, joined by newlines. The audio it
        hears is decoded to WAV 16 kHz, mono, int16.

    Raises:
        DocumentRefusedError: ``NOT_WHAT_IT_SAYS`` (PyAV cannot open it), ``UNREADABLE`` (it
            breaks mid-file), ``NO_SOUND`` (no audio stream, or an empty one),
            ``TOO_LONG_RECORDING`` (declared or decoded past *max_seconds*) or ``NO_SPEECH``.
    """
    import av  # noqa: PLC0415 - heavy; only the child opens a container
    from av.error import FFmpegError  # noqa: PLC0415

    try:
        container = av.open(str(path))
    except FFmpegError as exc:
        # PyAV's missing-file and permission errors are also OSError: a read problem, not a lie.
        reason = UNREADABLE if isinstance(exc, OSError) else NOT_WHAT_IT_SAYS
        raise DocumentRefusedError(reason) from exc
    with container:
        audio = container.streams.audio
        if not audio:
            raise DocumentRefusedError(NO_SOUND)
        declared = _declared_seconds(container, audio[0])
        if declared is not None and declared > max_seconds:
            raise DocumentRefusedError(TOO_LONG_RECORDING)
        total = _minutes(max_seconds if declared is None else declared)
        progress(0, total)
        try:
            windows = _windows(_pcm_chunks(container, audio[0]), max_seconds)
            heard = _transcribe(windows, total, progress)
        except FFmpegError as exc:
            raise DocumentRefusedError(UNREADABLE) from exc
    if not heard.lines:
        raise DocumentRefusedError(NO_SPEECH)
    return ("\n".join(heard.lines),)
