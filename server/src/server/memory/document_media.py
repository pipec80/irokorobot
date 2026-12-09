"""The text of a voice note or a video: its audio track, heard by Whisper (Plan 0091 Task 7).

Audio contract: WAV · 16 000 Hz · mono · int16. PyAV decodes the audio stream alone (never a
video frame) and resamples it to that contract; the audio is cut into consecutive 60-second
windows. ``media_pages`` (``iroko-admin docs add``) wraps each as a WAV and gives it to the
server's own Whisper decode (``stt.recording_window_text``); only one window is held in memory,
so an hour costs no more than a minute. ``media_windows`` (the document queue, Plan 0093 Task 6)
only decodes: it hands over the raw PCM of the minutes of a range and never loads Whisper, which
the server's own process runs on each window. Both run in the child process of
``document_extract`` (ADR 0042), cut the windows with the same code, and refuse alike with one of
the closed reasons of ``document_gate``. Nothing here logs a transcript.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import io
import math
from typing import TYPE_CHECKING, Final
import wave

from server.memory.document_gate import (
    MEDIA_CONTAINERS,
    NO_SOUND,
    NO_SPEECH,
    NOT_WHAT_IT_SAYS,
    TOO_LONG_RECORDING,
    UNREADABLE,
    DocumentRefusedError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from av.audio.stream import AudioStream
    from av.container import InputContainer
    from faster_whisper import WhisperModel

    from server.memory.document_gate import Progress

__all__ = ["SAMPLE_WIDTH", "WINDOW_BYTES", "media_pages", "media_windows", "wav_bytes"]

_SAMPLE_RATE: Final = 16_000
SAMPLE_WIDTH: Final = 2  # bytes of one int16 sample
_WINDOW_S: Final = 60
#: Bytes of PCM in a full 60-second window (16 kHz, mono, int16).
WINDOW_BYTES: Final = _WINDOW_S * _SAMPLE_RATE * SAMPLE_WIDTH
_SECONDS_PER_MINUTE: Final = 60
# FFmpeg follows nothing (ADR 0043 decision 3): the file is opened with the one demuxer of its
# extension and the `file` protocol alone, so a playlist or a concat script named as audio is no
# playlist (no request, no other file); and a container that is not one of these demuxers is
# refused (never hls, concat, ffconcat, m3u, tee or data). A MOV's external data references are
# never followed either (`enable_drefs` is off by default; it is stated so a change of default
# cannot open a local file). The demuxer is always forced, so its name is the one asked for.
_OPEN_OPTIONS: Final = {"protocol_whitelist": "file", "enable_drefs": "0"}
_ALLOWED_DEMUXERS: Final = frozenset(MEDIA_CONTAINERS.values())


@dataclass
class _Heard:
    """The lines Whisper heard, one per 60-second window that held speech."""

    lines: list[str] = field(default_factory=list, repr=False)  # the user's words: never in a repr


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


def wav_bytes(pcm: bytes) -> bytes:
    """Wrap raw PCM as WAV bytes.

    Args:
        pcm: Samples at 16 kHz, mono, int16 (little endian).

    Returns:
        WAV bytes: 16 kHz, mono, int16.
    """
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(SAMPLE_WIDTH)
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
    max_bytes = max_seconds * _SAMPLE_RATE * SAMPLE_WIDTH
    window = bytearray()
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > max_bytes:
            raise DocumentRefusedError(TOO_LONG_RECORDING)
        window += chunk
        while len(window) >= WINDOW_BYTES:
            yield bytes(window[:WINDOW_BYTES])
            del window[:WINDOW_BYTES]
    if window:
        yield bytes(window)
    elif total == 0:
        raise DocumentRefusedError(NO_SOUND)


def _load_model() -> WhisperModel:
    """The server's own Whisper model (loaded on its first use, so a cold load happens here)."""
    from server import stt  # noqa: PLC0415 - heavy; only the child transcribes

    return stt._get_model()


def _transcribe(
    windows: Iterator[bytes], total: int, progress: Progress, model: WhisperModel
) -> _Heard:
    """Whisper each window, keep the lines that are speech, and report the minutes done.

    Args:
        windows: Raw PCM windows — 16 kHz, mono, int16; each is wrapped as WAV (16 kHz, mono,
            int16) before Whisper sees it.
        total: The recording's minutes.
        progress: Told ``(minutes done, total)`` after each window.
        model: The loaded Whisper model (the caller loads it before the first report).
    """
    from server import stt  # noqa: PLC0415 - heavy; only the child transcribes

    heard = _Heard()
    for done, window in enumerate(windows, start=1):
        # The one decode of a window, shared with the server's own queue (no prompt, no hotwords).
        if text := stt.recording_window_text(model, wav_bytes(window)):
            heard.lines.append(text)
        progress(min(done, total), total)
    return heard


@contextmanager
def _recording(path: Path, max_seconds: int) -> Iterator[tuple[InputContainer, AudioStream, int]]:
    """Open a recording with its extension's demuxer alone and check it before any decode.

    Args:
        path: An audio or video file that passed the gate.
        max_seconds: The longest recording read.

    Yields:
        The open container, its first audio stream and the recording's minutes (the cap when the
        file declares no length).

    Raises:
        DocumentRefusedError: ``NOT_WHAT_IT_SAYS`` (not its extension's container, or one outside
            the closed list of demuxers), ``UNREADABLE`` (it cannot be read), ``NO_SOUND`` (no audio
            stream) or ``TOO_LONG_RECORDING`` (declared past *max_seconds*).
    """
    import av  # noqa: PLC0415 - heavy; only the child opens a container
    from av.error import FFmpegError  # noqa: PLC0415

    demuxer = MEDIA_CONTAINERS.get(path.suffix.lower())
    if demuxer is None:
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
    try:
        container = av.open(str(path), format=demuxer, options=dict(_OPEN_OPTIONS))
    except FFmpegError as exc:
        # PyAV's missing-file and permission errors are also OSError: a read problem, not a lie.
        reason = UNREADABLE if isinstance(exc, OSError) else NOT_WHAT_IT_SAYS
        raise DocumentRefusedError(reason) from exc
    with container:
        if container.format.name not in _ALLOWED_DEMUXERS:
            raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
        audio = container.streams.audio
        if not audio:
            raise DocumentRefusedError(NO_SOUND)
        declared = _declared_seconds(container, audio[0])
        if declared is not None and declared > max_seconds:
            raise DocumentRefusedError(TOO_LONG_RECORDING)
        yield container, audio[0], _minutes(max_seconds if declared is None else declared)


def _decoded_windows(
    container: InputContainer, stream: AudioStream, max_seconds: int
) -> Generator[bytes]:
    """The PCM windows of the audio stream (16 kHz, mono, int16); a broken file is a refusal.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` when FFmpeg fails mid-file, ``TOO_LONG_RECORDING`` or
            ``NO_SOUND`` (see ``_windows``).
    """
    from av.error import FFmpegError  # noqa: PLC0415 - heavy; only the child decodes

    try:
        yield from _windows(_pcm_chunks(container, stream), max_seconds)
    except FFmpegError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc


def media_pages(path: Path, *, max_seconds: int = 3600, progress: Progress) -> tuple[str, ...]:
    """Transcribe the audio track of a voice note or a video.

    Args:
        path: An audio or video file that passed the gate, opened with the demuxer of its
            extension alone (``MEDIA_CONTAINERS``), whatever its bytes say.
        max_seconds: The longest recording read; one hour by default.
        progress: Told ``(minutes_done, total_minutes)``; first ``(0, total)`` once the length is
            known and Whisper has loaded (the first report opens the window of the first minute,
            so a cold model load never eats it), then once per window. A file that declares no
            length reports the cap as its total, so the parent's time limit covers the worst case.

    Returns:
        One page: one line per 60-second window with speech, joined by newlines. The audio it
        hears is decoded to WAV 16 kHz, mono, int16.

    Raises:
        DocumentRefusedError: ``NOT_WHAT_IT_SAYS`` (not its extension's container, or one outside
            the closed list of demuxers), ``UNREADABLE`` (it breaks mid-file), ``NO_SOUND`` (no
            audio stream, or an empty one), ``TOO_LONG_RECORDING`` (declared or decoded past
            *max_seconds*) or ``NO_SPEECH``.
    """
    with _recording(path, max_seconds) as (container, stream, total):
        model = _load_model()
        progress(0, total)
        heard = _transcribe(
            _decoded_windows(container, stream, max_seconds), total, progress, model
        )
    if not heard.lines:
        raise DocumentRefusedError(NO_SPEECH)
    return ("\n".join(heard.lines),)


def media_windows(
    path: Path,
    first: int,
    count: int,
    *,
    max_seconds: int = 3600,
    progress: Progress,
    emit: Callable[[int, bytes], None],
) -> None:
    """Decode the minutes *first* to *first + count - 1* of a recording as PCM windows.

    The queue's child (Plan 0093 Task 6): it opens and checks the file as ``media_pages`` does and
    cuts the windows with the same code, but it never loads Whisper; the server's own process hears
    each window. The windows before *first* are decoded and discarded, never sought to, so each
    window is sample for sample the one an uninterrupted reading cuts (a seek lands on a packet
    boundary and starts the resampler afresh). Nothing after the last wanted window is decoded.

    Args:
        path: An audio or video file that passed the gate, opened with the demuxer of its
            extension alone (``MEDIA_CONTAINERS``).
        first: The first minute, from zero.
        count: How many minutes, at least one; the last window of a recording may be shorter.
        max_seconds: The longest recording read; one hour by default.
        progress: Told ``(minutes_passed, total)`` first as ``(0, total)`` and then after every
            minute it passes, wanted or not, so the parent's window renews. The total is the
            declared length in minutes (the cap when none is declared), an estimate: it is never
            passed, so the windows past it are still handed over.
        emit: Called with each wanted window's minute and its raw PCM — 16 kHz, mono, int16 (no
            WAV header; ``wav_bytes`` wraps it). A recording that ends sooner hands over fewer.

    Raises:
        DocumentRefusedError: ``NOT_WHAT_IT_SAYS``, ``UNREADABLE``, ``NO_SOUND`` or
            ``TOO_LONG_RECORDING``, as in ``media_pages``.
    """
    stop = first + count
    with _recording(path, max_seconds) as (container, stream, total):
        progress(0, total)
        with closing(_decoded_windows(container, stream, max_seconds)) as windows:
            for index, window in enumerate(windows):
                if index >= first:
                    emit(index, window)
                progress(min(index + 1, total), total)
                if index + 1 >= stop:
                    break
