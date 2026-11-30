"""Plan 0091 Task 7: a voice note or a video becomes text, its audio track only.

Audio contract: WAV 16 kHz, mono, int16 (what the fake Whisper receives). Canary media is built
here with ``wave`` and PyAV; Whisper is a fake, so no model loads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import inspect
import io
import math
from typing import TYPE_CHECKING
import wave

import av
import numpy as np
import pytest
from server.memory import document_media
from server.memory.document_gate import (
    NO_SOUND,
    NO_SPEECH,
    NOT_WHAT_IT_SAYS,
    TOO_LONG_RECORDING,
    DocumentRefusedError,
)
from server.memory.document_media import media_pages

from server import stt

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from av.container import InputContainer
    from av.stream import Stream

pytestmark = pytest.mark.unit

_RATE = 16_000
_WINDOW_S = 60
_HALLUCINATION = "Subtítulos por la comunidad de Amara.org"


@dataclass
class _FakeWhisper:
    """Stands in for ``stt._get_model`` and ``stt.run_whisper``; keeps what it was given."""

    texts: Callable[[int], str] = lambda index: f"linea {index}"
    wavs: list[bytes] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    prompts: list[str | None] = field(default_factory=list)

    def get_model(self) -> object:
        self.events.append("model")
        return object()

    def run(
        self, _model: object, audio: bytes, options: stt.WhisperDecodeOptions, hotwords: str | None
    ) -> stt.Transcript:
        assert hotwords is None
        self.prompts.append(options.initial_prompt)
        self.wavs.append(audio)
        return stt.Transcript(
            text=self.texts(len(self.wavs) - 1), confidence=None, clip_s=0.0, after_vad_s=0.0
        )


@pytest.fixture
def whisper(monkeypatch: pytest.MonkeyPatch) -> _FakeWhisper:
    fake = _FakeWhisper()
    monkeypatch.setattr(stt, "_get_model", fake.get_model)
    monkeypatch.setattr(stt, "run_whisper", fake.run)
    return fake


@dataclass
class _Progress:
    calls: list[tuple[int, int]] = field(default_factory=list)

    def __call__(self, done: int, total: int) -> None:
        self.calls.append((done, total))


def _wav(path: Path, seconds: float, *, tone: bool = False) -> Path:
    """A 16 kHz mono int16 WAV of silence (or a 440 Hz tone) lasting *seconds*."""
    count = int(_RATE * seconds)
    if tone:
        samples = (np.sin(2 * np.pi * 440 * np.arange(count) / _RATE) * 8000).astype(np.int16)
        frames = samples.tobytes()
    else:
        frames = bytes(2 * count)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes(frames)
    return path


def _mux(path: Path, *, audio_s: float | None, video_s: float | None) -> Path:
    """An MP4 (or M4A) with an AAC mono track of *audio_s* and/or a tiny MPEG-4 video."""
    rate = 44_100
    with av.open(str(path), "w") as out:
        audio = out.add_stream("aac", rate=rate, layout="mono") if audio_s else None
        video = out.add_stream("mpeg4", rate=5) if video_s else None
        if video is not None:
            video.width = 64
            video.height = 64
            video.pix_fmt = "yuv420p"
        if audio is not None and audio_s:
            count = int(rate * audio_s)
            tone = (np.sin(2 * np.pi * 440 * np.arange(count) / rate) * 8000).astype(np.int16)
            for start in range(0, count, rate // 10):
                chunk = np.ascontiguousarray(tone[start : start + rate // 10].reshape(1, -1))
                frame = av.AudioFrame.from_ndarray(chunk, format="s16", layout="mono")
                frame.sample_rate = rate
                frame.pts = start
                frame.time_base = Fraction(1, rate)
                out.mux(audio.encode(frame))
            out.mux(audio.encode(None))
        if video is not None and video_s:
            for index in range(int(video_s * 5)):
                image = np.full((64, 64, 3), (index * 20) % 255, dtype=np.uint8)
                out.mux(video.encode(av.VideoFrame.from_ndarray(image, format="rgb24")))
            out.mux(video.encode(None))
    return path


class _SpyContainer:
    """Wraps a real PyAV container and records how it is read."""

    def __init__(self, real: InputContainer, *, forbid_demux: bool) -> None:
        self._real = real
        self._forbid_demux = forbid_demux
        self.demuxed: list[tuple[str, ...]] = []
        self.packet_types: set[str] = set()
        self.decoded_whole = False

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def __enter__(self) -> _SpyContainer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._real.close()

    def close(self) -> None:
        self._real.close()

    def demux(self, *streams: Stream) -> Iterator[av.Packet]:
        assert not self._forbid_demux, "the file was read although it is over its length"
        self.demuxed.append(tuple(stream.type for stream in streams))
        for packet in self._real.demux(*streams):
            self.packet_types.add(packet.stream.type)
            yield packet

    def decode(self, *_streams: Stream) -> Iterator[object]:
        self.decoded_whole = True
        raise AssertionError("container.decode() would decode a video frame")


def _spy(monkeypatch: pytest.MonkeyPatch, *, forbid_demux: bool = False) -> list[_SpyContainer]:
    spies: list[_SpyContainer] = []
    real_open = av.open

    def _open(path: str) -> _SpyContainer:
        spy = _SpyContainer(real_open(path), forbid_demux=forbid_demux)
        spies.append(spy)
        return spy

    monkeypatch.setattr(av, "open", _open)
    return spies


def _header(audio: bytes) -> tuple[int, int, int, int]:
    with wave.open(io.BytesIO(audio), "rb") as handle:
        return (
            handle.getframerate(),
            handle.getnchannels(),
            handle.getsampwidth(),
            handle.getnframes(),
        )


def _refusal(path: Path, *, max_seconds: int = 3600) -> str:
    with pytest.raises(DocumentRefusedError) as info:
        media_pages(path, max_seconds=max_seconds, progress=_Progress())
    return info.value.reason


def test_the_default_cap_is_one_hour() -> None:
    assert inspect.signature(media_pages).parameters["max_seconds"].default == 3600


def test_a_wav_gives_one_line_per_sixty_second_window(
    tmp_path: Path, whisper: _FakeWhisper
) -> None:
    progress = _Progress()

    pages = media_pages(_wav(tmp_path / "note.wav", 130), progress=progress)

    assert pages == ("linea 0\nlinea 1\nlinea 2",)
    assert progress.calls == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert [_header(wav)[:3] for wav in whisper.wavs] == [(_RATE, 1, 2)] * 3
    assert [_header(wav)[3] for wav in whisper.wavs] == [
        _WINDOW_S * _RATE,
        _WINDOW_S * _RATE,
        10 * _RATE,
    ]


def test_a_recording_is_decoded_without_the_conversation_prompt(
    tmp_path: Path, whisper: _FakeWhisper
) -> None:
    # Hardware, 2026-11-30: a video's music came back as the prompt, line after line.
    media_pages(_wav(tmp_path / "note.wav", 70), progress=_Progress())

    assert whisper.prompts == [None, None]


def test_the_total_is_told_before_whisper_loads(tmp_path: Path, whisper: _FakeWhisper) -> None:
    def _progress(done: int, total: int) -> None:
        whisper.events.append(f"progress {done} {total}")

    media_pages(_wav(tmp_path / "note.wav", 130), progress=_progress)

    assert whisper.events[:2] == ["progress 0 3", "model"]


def test_a_short_tone_is_one_window_and_one_minute(tmp_path: Path, whisper: _FakeWhisper) -> None:
    progress = _Progress()

    pages = media_pages(_wav(tmp_path / "beep.wav", 2, tone=True), progress=progress)

    assert pages == ("linea 0",)
    assert progress.calls == [(0, 1), (1, 1)]


def test_an_m4a_is_resampled_to_the_contract(tmp_path: Path, whisper: _FakeWhisper) -> None:
    pages = media_pages(_mux(tmp_path / "note.m4a", audio_s=2, video_s=None), progress=_Progress())

    assert pages == ("linea 0",)
    rate, channels, width, frames = _header(whisper.wavs[0])
    assert (rate, channels, width) == (_RATE, 1, 2)
    assert math.isclose(frames, 2 * _RATE, rel_tol=0.1)


def test_a_video_is_read_from_its_audio_track_and_no_frame_is_decoded(
    tmp_path: Path, whisper: _FakeWhisper, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = _mux(tmp_path / "clip.mp4", audio_s=2, video_s=2)
    spies = _spy(monkeypatch)

    pages = media_pages(clip, progress=_Progress())

    assert pages == ("linea 0",)
    assert [spy.demuxed for spy in spies] == [[("audio",)]]
    assert spies[0].packet_types == {"audio"}
    assert not spies[0].decoded_whole


def test_a_file_with_only_video_has_no_sound(tmp_path: Path, whisper: _FakeWhisper) -> None:
    reason = _refusal(_mux(tmp_path / "mute.mp4", audio_s=None, video_s=2))

    assert reason == NO_SOUND
    assert not whisper.wavs


def test_a_recording_declared_over_the_cap_is_refused_before_any_decode(
    tmp_path: Path, whisper: _FakeWhisper, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_note = _wav(tmp_path / "long.wav", 5)
    _spy(monkeypatch, forbid_demux=True)
    progress = _Progress()

    with pytest.raises(DocumentRefusedError) as info:
        media_pages(long_note, max_seconds=2, progress=progress)

    assert info.value.reason == TOO_LONG_RECORDING
    assert not progress.calls
    assert not whisper.events


def test_an_undeclared_length_is_refused_as_soon_as_the_audio_passes_the_cap(
    tmp_path: Path, whisper: _FakeWhisper, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_media, "_declared_seconds", lambda _container, _stream: None)
    progress = _Progress()

    with pytest.raises(DocumentRefusedError) as info:
        media_pages(_wav(tmp_path / "long.wav", 5), max_seconds=1, progress=progress)

    assert info.value.reason == TOO_LONG_RECORDING
    assert progress.calls == [(0, 1)]
    assert not whisper.wavs


def test_a_text_renamed_mp3_is_not_what_it_says(tmp_path: Path, whisper: _FakeWhisper) -> None:
    fake = tmp_path / "text.mp3"
    fake.write_text("this is only text, not audio\n" * 50, encoding="utf-8")

    assert _refusal(fake) == NOT_WHAT_IT_SAYS
    assert not whisper.events


def test_a_hallucinated_window_is_dropped(tmp_path: Path, whisper: _FakeWhisper) -> None:
    whisper.texts = lambda index: _HALLUCINATION if index == 1 else f"linea {index}"

    pages = media_pages(_wav(tmp_path / "note.wav", 130), progress=_Progress())

    assert pages == ("linea 0\nlinea 2",)


def test_nothing_heard_is_no_speech(tmp_path: Path, whisper: _FakeWhisper) -> None:
    whisper.texts = lambda index: "  " if index == 0 else _HALLUCINATION

    assert _refusal(_wav(tmp_path / "note.wav", 70)) == NO_SPEECH
