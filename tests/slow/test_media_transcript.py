"""Plan 0091 Task 7: the real Piper and Whisper through ``media_pages`` (slow: loads both models).

Audio contract: WAV 16 kHz, mono, int16. A canary Spanish sentence is synthesised with Piper,
muxed with PyAV into an ``.m4a`` and into an ``.mp4`` with a tiny video stream, and read back.
Skipped when Piper's voice or Whisper's model is not on this machine.
"""

from __future__ import annotations

from fractions import Fraction
import io
from typing import TYPE_CHECKING
import unicodedata
import wave

import av
import numpy as np
import pytest
from server.memory.document_media import media_pages
from server.settings import settings

from server import tts

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.slow

_SENTENCE = "La llave del armario azul está guardada en el cajón de la cocina."
_CANARY = "armario"
_RATE = 16_000


def _whisper_is_cached() -> bool:
    """Whether the configured Whisper model is on disk (the one legitimate reason to skip)."""
    from faster_whisper.utils import download_model  # noqa: PLC0415 - deferred heavy import
    from huggingface_hub.errors import LocalEntryNotFoundError  # noqa: PLC0415

    try:
        download_model(settings.whisper_model, local_files_only=True)
    except LocalEntryNotFoundError:
        return False
    return True


@pytest.fixture
def speech(piper_voice_path: object) -> np.ndarray:
    """The canary sentence as int16 samples at 16 kHz mono (Piper, resampled to the contract)."""
    if not _whisper_is_cached():
        pytest.skip(f"Whisper model {settings.whisper_model!r} not cached on this machine")
    wav, _duration_ms = tts._synthesize_sync(_SENTENCE)
    with wave.open(io.BytesIO(wav), "rb") as handle:
        assert (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (
            _RATE,
            1,
            2,
        )
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)


def _mux(path: Path, samples: np.ndarray, *, with_video: bool) -> Path:
    """Write *samples* (16 kHz mono int16) as AAC into *path*, plus a tiny video when asked."""
    with av.open(str(path), "w") as out:
        audio = out.add_stream("aac", rate=_RATE, layout="mono")
        video = out.add_stream("mpeg4", rate=5) if with_video else None
        if video is not None:
            video.width = 64
            video.height = 64
            video.pix_fmt = "yuv420p"
        step = _RATE // 10
        for start in range(0, len(samples), step):
            chunk = np.ascontiguousarray(samples[start : start + step].reshape(1, -1))
            frame = av.AudioFrame.from_ndarray(chunk, format="s16", layout="mono")
            frame.sample_rate = _RATE
            frame.pts = start
            frame.time_base = Fraction(1, _RATE)
            out.mux(audio.encode(frame))
        out.mux(audio.encode(None))
        if video is not None:
            for index in range(int(len(samples) / _RATE * 5) + 1):
                image = np.full((64, 64, 3), (index * 20) % 255, dtype=np.uint8)
                out.mux(video.encode(av.VideoFrame.from_ndarray(image, format="rgb24")))
            out.mux(video.encode(None))
    return path


def _folded(pages: tuple[str, ...]) -> str:
    text = unicodedata.normalize("NFKD", " ".join(pages).casefold())
    return "".join(c for c in text if not unicodedata.combining(c))


def test_a_voice_note_is_heard(tmp_path: Path, speech: np.ndarray) -> None:
    note = _mux(tmp_path / "note.m4a", speech, with_video=False)

    pages = media_pages(note, progress=lambda _done, _total: None)

    assert _CANARY in _folded(pages)


def test_a_video_is_heard_from_its_audio_track(tmp_path: Path, speech: np.ndarray) -> None:
    clip = _mux(tmp_path / "clip.mp4", speech, with_video=True)

    pages = media_pages(clip, progress=lambda _done, _total: None)

    assert _CANARY in _folded(pages)
