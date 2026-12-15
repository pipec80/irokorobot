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
import socket
from types import SimpleNamespace
from typing import TYPE_CHECKING
import wave

import av
from av.audio.stream import AudioStream
import numpy as np
import pytest
from server.memory import document_media
from server.memory.document_gate import (
    NO_SOUND,
    NO_SPEECH,
    NOT_WHAT_IT_SAYS,
    TOO_LONG_RECORDING,
    DocumentRefusedError,
    check_file,
    rule_for,
)
from server.memory.document_media import WINDOW_BYTES, media_pages, media_windows, wav_bytes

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


_MPEG_FRAME = b"\xff\xfb\x90\x64" + bytes(413)  # MPEG-1 Layer III, 128 kbps, 44.1 kHz: silence


def _mp3(path: Path, *, id3: bool) -> Path:
    """An MP3 of about two seconds of silence, with or without an ID3 tag before the frames."""
    path.write_bytes((b"ID3\x04\x00\x00\x00\x00\x00\x00" if id3 else b"") + _MPEG_FRAME * 80)
    return path


def _ogg(path: Path, codec: str) -> Path:
    """An Ogg file (FLAC or Opus audio) holding one second of a tone: 48 kHz, mono."""
    rate, size = 48_000, 960
    with av.open(str(path), "w", format="ogg") as out:
        stream = out.add_stream(codec, rate=rate, layout="mono")
        assert isinstance(stream, AudioStream)
        stream.codec_context.options = {"strict": "experimental"}
        tone = (np.sin(2 * np.pi * 440 * np.arange(rate) / rate) * 0.25).astype(np.float32)
        for start in range(0, rate - size, size):
            chunk = np.ascontiguousarray(tone[start : start + size].reshape(1, -1))
            frame = av.AudioFrame.from_ndarray(chunk, format="flt", layout="mono")
            frame.sample_rate = rate
            frame.pts = start
            frame.time_base = Fraction(1, rate)
            out.mux(stream.encode(frame))
        out.mux(stream.encode(None))
    return path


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


class _Renamed(_SpyContainer):
    """A real container that reports another demuxer name (a stand-in for a probing surprise)."""

    def __init__(self, real: InputContainer, name: str) -> None:
        super().__init__(real, forbid_demux=False)
        self.format = SimpleNamespace(name=name)


@dataclass
class _Opens:
    """Every ``av.open`` call: the path, how it was asked to read it, and the container it gave."""

    paths: list[str] = field(default_factory=list)
    asked: list[tuple[str | None, dict[str, str] | None]] = field(default_factory=list)
    containers: list[_SpyContainer] = field(default_factory=list)


def _spy(
    monkeypatch: pytest.MonkeyPatch, *, forbid_demux: bool = False, renamed: str | None = None
) -> _Opens:
    opens = _Opens()
    real_open = av.open

    def _open(
        path: str, *, format: str | None = None, options: dict[str, str] | None = None
    ) -> _SpyContainer:
        opens.paths.append(path)
        opens.asked.append((format, options))
        real = real_open(path, format=format, options=options)
        spy = (
            _SpyContainer(real, forbid_demux=forbid_demux)
            if renamed is None
            else _Renamed(real, renamed)
        )
        opens.containers.append(spy)
        return spy

    monkeypatch.setattr(av, "open", _open)
    return opens


def _loopback(listener: socket.socket) -> str:
    """The URL of a listener on this machine: a request made to it would be seen."""
    return f"http://127.0.0.1:{listener.getsockname()[1]}/seg0.ts"


def _contacted(listener: socket.socket) -> bool:
    """Whether anything connected to *listener* (a connection waits in its backlog)."""
    try:
        listener.accept()
    except TimeoutError:
        return False
    return True


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        server.settimeout(0.3)
        yield server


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


def test_the_first_report_comes_after_whisper_has_loaded(
    tmp_path: Path, whisper: _FakeWhisper
) -> None:
    """ADR 0043 decision 4: the first report opens the 30 s window of the first minute, so a cold
    model load must not eat it (the load comes before the report)."""

    def _progress(done: int, total: int) -> None:
        whisper.events.append(f"progress {done} {total}")

    media_pages(_wav(tmp_path / "note.wav", 130), progress=_progress)

    assert whisper.events[:2] == ["model", "progress 0 3"]
    assert whisper.events.count("model") == 1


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
    opens = _spy(monkeypatch)

    pages = media_pages(clip, progress=_Progress())

    assert pages == ("linea 0",)
    assert [spy.demuxed for spy in opens.containers] == [[("audio",)]]
    assert opens.containers[0].packet_types == {"audio"}
    assert not opens.containers[0].decoded_whole


def test_a_file_with_only_video_has_no_sound(tmp_path: Path, whisper: _FakeWhisper) -> None:
    reason = _refusal(_mux(tmp_path / "mute.mp4", audio_s=None, video_s=2))

    assert reason == NO_SOUND
    assert not whisper.wavs
    assert not whisper.events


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


def _canary(path: Path) -> Path:
    """A real recording of the extension's own container, about two seconds long."""
    match path.suffix:
        case ".mp3":
            return _mp3(path, id3=not path.stem.startswith("bare"))
        case ".ogg":
            return _ogg(path, "flac")
        case ".opus":
            return _ogg(path, "opus")
        case ".wav":
            return _wav(path, 2, tone=True)
        case ".m4a":
            return _mux(path, audio_s=2, video_s=None)
        case _:
            return _mux(path, audio_s=2, video_s=2)


@pytest.mark.parametrize(
    "name, demuxer",
    [
        ("note.mp3", "mp3"),
        ("bare.mp3", "mp3"),
        ("note.m4a", "mov"),
        ("note.ogg", "ogg"),
        ("note.opus", "ogg"),
        ("note.wav", "wav"),
        ("clip.mp4", "mov"),
        ("clip.mov", "mov"),
    ],
)
def test_every_real_recording_passes_the_gate_and_opens_with_its_own_demuxer_alone(
    tmp_path: Path,
    whisper: _FakeWhisper,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    demuxer: str,
) -> None:
    path = _canary(tmp_path / name)
    check_file(path, rule_for(path))
    opens = _spy(monkeypatch)

    pages = media_pages(path, progress=_Progress())

    assert pages == ("linea 0",)
    # The `file` protocol alone, and no external data reference of a MOV followed (fix round 1).
    assert opens.asked == [(demuxer, {"protocol_whitelist": "file", "enable_drefs": "0"})]


def _disguised(folder: Path, kind: str, server: socket.socket) -> Path:
    """A text playlist named as audio, with a real recording beside it that it points at."""
    _wav(folder / "other.wav", 2, tone=True)
    match kind:
        case "hls_http":
            path = folder / "note.mp3"
            text = f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{_loopback(server)}\n"
        case "concat":
            path = folder / "note.wav"
            text = "ffconcat version 1.0\nfile 'other.wav'\n"
        case _:
            path = folder / "note.m4a"
            text = "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:other.wav\n#EXT-X-ENDLIST\n"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", ["hls_http", "concat", "hls_file"])
def test_a_playlist_named_as_audio_is_refused_by_the_gate(
    tmp_path: Path, listener: socket.socket, kind: str
) -> None:
    path = _disguised(tmp_path, kind, listener)

    with pytest.raises(DocumentRefusedError) as info:
        check_file(path, rule_for(path))

    assert info.value.reason == NOT_WHAT_IT_SAYS


@pytest.mark.parametrize("kind", ["hls_http", "concat", "hls_file"])
def test_with_the_gate_bypassed_the_child_follows_no_playlist(
    tmp_path: Path,
    whisper: _FakeWhisper,
    monkeypatch: pytest.MonkeyPatch,
    listener: socket.socket,
    kind: str,
) -> None:
    """H12: the child opens one file only, makes no request and decodes nothing.

    The listener is on this machine (127.0.0.1): a request FFmpeg made to the playlist's URL
    would wait in its backlog, which Python's own ``socket`` patching could not see.
    """
    path = _disguised(tmp_path, kind, listener)
    opens = _spy(monkeypatch)
    progress = _Progress()

    with pytest.raises(DocumentRefusedError) as info:
        media_pages(path, progress=progress)

    assert info.value.reason == NOT_WHAT_IT_SAYS
    assert opens.paths == [str(path)]  # the recording beside it was never opened
    assert not progress.calls
    assert not whisper.events
    assert not _contacted(listener)


@pytest.mark.parametrize("name", ["hls", "applehttp", "concat", "ffconcat", "m3u", "tee", "data"])
def test_a_container_outside_the_closed_list_of_demuxers_is_refused(
    tmp_path: Path, whisper: _FakeWhisper, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    opens = _spy(monkeypatch, renamed=name)

    assert _refusal(_wav(tmp_path / "note.wav", 2, tone=True)) == NOT_WHAT_IT_SAYS

    assert opens.containers[0].demuxed == []
    assert not whisper.events


def test_the_closed_list_of_demuxers_is_exactly_the_four_the_extensions_force() -> None:
    assert {"mp3", "ogg", "wav", "mov"} == document_media._ALLOWED_DEMUXERS


def test_a_hallucinated_window_is_dropped(tmp_path: Path, whisper: _FakeWhisper) -> None:
    whisper.texts = lambda index: _HALLUCINATION if index == 1 else f"linea {index}"

    pages = media_pages(_wav(tmp_path / "note.wav", 130), progress=_Progress())

    assert pages == ("linea 0\nlinea 2",)


def test_nothing_heard_is_no_speech(tmp_path: Path, whisper: _FakeWhisper) -> None:
    whisper.texts = lambda index: "  " if index == 0 else _HALLUCINATION

    assert _refusal(_wav(tmp_path / "note.wav", 70)) == NO_SPEECH


# --- the child's range: the windows of minutes ``first`` to ``first + count - 1`` (Plan 0093 Task 6)


@dataclass
class _Emitted:
    """What ``media_windows`` handed over, in order: ``(minute, PCM)``."""

    windows: list[tuple[int, bytes]] = field(default_factory=list)

    def __call__(self, index: int, pcm: bytes) -> None:
        self.windows.append((index, pcm))


def _range(
    path: Path, first: int, count: int, *, max_seconds: int = 3600
) -> tuple[_Emitted, _Progress]:
    emitted, progress = _Emitted(), _Progress()
    media_windows(path, first, count, max_seconds=max_seconds, progress=progress, emit=emitted)
    return emitted, progress


def _boom(*_args: object, **_kwargs: object) -> object:
    raise AssertionError("a queued recording's child never loads or runs Whisper")


def test_the_range_hands_over_only_its_minutes_as_pcm_windows(tmp_path: Path) -> None:
    emitted, _ = _range(_wav(tmp_path / "note.wav", 130, tone=True), 1, 2)

    assert [index for index, _pcm in emitted.windows] == [1, 2]
    assert [len(pcm) for _index, pcm in emitted.windows] == [WINDOW_BYTES, 10 * _RATE * 2]


def test_the_range_never_loads_or_runs_whisper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stt, "_get_model", _boom)
    monkeypatch.setattr(stt, "run_whisper", _boom)

    emitted, _ = _range(_wav(tmp_path / "note.wav", 70, tone=True), 0, 2)

    assert len(emitted.windows) == 2


def test_a_window_is_the_one_an_uninterrupted_docs_add_hands_to_whisper(
    tmp_path: Path, whisper: _FakeWhisper
) -> None:
    """The range decodes from the start and discards, so its windows are sample for sample the
    ones ``media_pages`` cuts from one continuous decode (an AAC track, resampled 44.1 to 16 kHz)."""
    note = _mux(tmp_path / "note.m4a", audio_s=130, video_s=None)
    media_pages(note, progress=_Progress())
    emitted, _ = _range(note, 1, 2)

    assert len(whisper.wavs) == 3
    assert [wav_bytes(pcm) for _index, pcm in emitted.windows] == whisper.wavs[1:]


def test_the_range_reports_every_minute_it_passes_so_the_parent_s_window_renews(
    tmp_path: Path,
) -> None:
    _, progress = _range(_wav(tmp_path / "note.wav", 190, tone=True), 2, 1)

    assert progress.calls == [(0, 4), (1, 4), (2, 4), (3, 4)]  # it stops after its last minute


def test_a_range_past_the_end_hands_over_nothing(tmp_path: Path) -> None:
    emitted, progress = _range(_wav(tmp_path / "note.wav", 70, tone=True), 5, 2)

    assert emitted.windows == []
    assert progress.calls[0] == (0, 2)


def test_a_declared_length_that_is_short_never_reports_past_its_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declared length is an estimate (a VBR MP3, an AAC tail): the windows are the truth."""
    monkeypatch.setattr(document_media, "_declared_seconds", lambda _container, _stream: 100.0)

    emitted, progress = _range(_wav(tmp_path / "note.wav", 130, tone=True), 0, 5)

    assert [index for index, _pcm in emitted.windows] == [0, 1, 2]
    assert progress.calls == [(0, 2), (1, 2), (2, 2), (2, 2)]


def test_a_file_with_no_declared_length_reports_the_cap_as_its_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_media, "_declared_seconds", lambda _container, _stream: None)

    _, progress = _range(_wav(tmp_path / "note.wav", 70, tone=True), 0, 1)

    assert progress.calls[0] == (0, 60)


def _text_named_as_mp3(folder: Path) -> Path:
    fake = folder / "text.mp3"
    fake.write_text("solo texto, no es audio\n" * 50, encoding="utf-8")
    return fake


@pytest.mark.parametrize(
    "build, reason",
    [
        (lambda folder: _mux(folder / "mute.mp4", audio_s=None, video_s=2), NO_SOUND),
        (lambda folder: _wav(folder / "long.wav", 5), TOO_LONG_RECORDING),
        (_text_named_as_mp3, NOT_WHAT_IT_SAYS),
    ],
)
def test_the_range_refuses_what_media_pages_refuses(
    tmp_path: Path, build: Callable[[Path], Path], reason: str
) -> None:
    path = build(tmp_path)
    with pytest.raises(DocumentRefusedError) as info:
        _range(path, 0, 1, max_seconds=2 if reason == TOO_LONG_RECORDING else 3600)

    assert info.value.reason == reason


def test_the_range_opens_the_container_with_the_allowlisted_demuxer_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opens = _spy(monkeypatch)

    _range(_wav(tmp_path / "note.wav", 2, tone=True), 0, 1)

    assert opens.asked == [("wav", {"protocol_whitelist": "file", "enable_drefs": "0"})]


def test_a_window_is_a_wav_in_the_audio_contract() -> None:
    wav = wav_bytes(bytes(WINDOW_BYTES))

    assert _header(wav) == (_RATE, 1, 2, _WINDOW_S * _RATE)
