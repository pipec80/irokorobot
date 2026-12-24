"""A recording read by minute windows, heard by the server's own Whisper (Plan 0093 Task 6).

``document_range_media.read_recording_range`` reads a queued voice note or video one minute at a
time: the isolated child only decodes the container (the real child here, on a canary WAV, or a
fake that writes the protocol), and a fake transcriber stands for ``stt.transcribe_recording_window``
(Audio contract: each window it is handed is a WAV, 16 kHz, mono, int16). Every file is an
invented canary written into a temporary folder.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import io
from pathlib import Path
import sys
from typing import TYPE_CHECKING
import wave
import zlib

import numpy as np
import pytest
from server.memory import document_extract, document_range, document_range_media
from server.memory.document_gate import rule_for
from server.memory.document_range import RangeOutcome
from server.memory.document_range_media import read_recording_range

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

pytestmark = [pytest.mark.integration, pytest.mark.process]

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "documents"
_REFUSED_READING = "No pude leer ese archivo."
_NOT_WHAT_IT_SAYS = "Ese archivo no es lo que dice su extensión; no lo abro."
_GUIDE_PDF = _FIXTURES / "guia-cuidados-rodilla.pdf"
_FAKE_FILES = {"wav": b"RIFF\x00\x00\x00\x00WAVE fake"}
type _Handed = list[tuple[int, str, float | None]]

# What a fake child needs to speak the protocol: the run's token as its first argument, as the real
# child gets ``--token``; ``U(index, text, confidence, ocr)`` is a unit on stdout and
# ``PR(done, total)`` a progress line.
_UNIT_SAY = (
    "import sys, json, time\nT = sys.argv[1]\n"
    "def U(index, text='zz', confidence=None, ocr=False):\n"
    "    entry = {'index': index, 'text': text, 'confidence': confidence, 'ocr': ocr}\n"
    "    sys.stdout.write(f'{T} unit ' + json.dumps(entry) + '\\n'); sys.stdout.flush()\n"
    "def PR(done, total):\n"
    "    sys.stderr.write(f'{T} progress {done} {total}\\n'); sys.stderr.flush()\n"
)


def _fake_file(tmp_path: Path, suffix: str) -> Path:
    path = tmp_path / f"falso.{suffix}"
    path.write_bytes(_FAKE_FILES[suffix])
    return path


def _fake_range_child(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> list[tuple[str, tuple[int, int] | None]]:
    """Replace the child by *script*; returns the ``(format, range)`` of each child started."""
    asked: list[tuple[str, tuple[int, int] | None]] = []

    def command(
        _path: Path, stored: str, token: str, unit_range: tuple[int, int] | None = None
    ) -> Sequence[str]:
        asked.append((stored, unit_range))
        return [sys.executable, "-c", _UNIT_SAY + script, token]

    monkeypatch.setattr(document_extract, "_child_command", command)
    return asked


# --- a recording read by minute windows, heard by the server's own Whisper (Plan 0093 Task 6) -------
# The child only decodes the container to PCM windows (the real child here, on a canary WAV); a fake
# transcriber stands for ``stt.transcribe_recording_window``. ``W(index, size)`` is a fake child's
# window: the unit's text carries the window's PCM in base64.

_WINDOW_SAY = (
    "import base64\nW = lambda index, size=3200: U(index, base64.b64encode(bytes(size)).decode())\n"
)
_RATE = 16_000
_WINDOW_BYTES = 60 * _RATE * 2


def _canary_wav(path: Path, seconds: int) -> Path:
    """A 16 kHz mono int16 WAV of *seconds* of a tone whose phase differs in every window."""
    count = _RATE * seconds
    tone = (np.sin(2 * np.pi * np.arange(count) / _RATE) * 8000).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_RATE)
        handle.writeframes(tone.tobytes())
    return path


def _crc_text(wav: bytes) -> str:
    """What the fake Whisper hears: a text that is a function of the window's WAV bytes alone."""
    return f"minuto canario {zlib.crc32(wav):08x}"


@dataclass
class _Transcriber:
    """Stands in for ``stt.transcribe_recording_window``: keeps every WAV it was given."""

    texts: dict[int, str] = field(default_factory=dict, repr=False)
    wavs: list[bytes] = field(default_factory=list, repr=False)
    hook: Callable[[int], None] | None = None
    fail_at: int | None = None

    async def __call__(self, wav: bytes) -> str:
        position = len(self.wavs)
        self.wavs.append(wav)
        if position == self.fail_at:
            raise RuntimeError("fallo canario")
        if self.hook is not None:
            self.hook(position)
        return self.texts.get(position, _crc_text(wav))


@dataclass
class _Idle:
    """A gate that is idle until it has been asked *times* times."""

    times: int | None = None
    asked: int = 0

    def __call__(self) -> bool:
        self.asked += 1
        return self.times is None or self.asked <= self.times


async def _recording(
    path: Path,
    first: int,
    count: int,
    transcribe: _Transcriber,
    *,
    cancel: asyncio.Event | None = None,
    idle: Callable[[], bool] = lambda: True,
) -> tuple[RangeOutcome, _Handed]:
    """One batch of a recording through ``read_recording_range``: its outcome and its units."""
    handed: _Handed = []

    async def on_unit(index: int, text: str, confidence: float | None) -> None:
        handed.append((index, text, confidence))

    outcome = await read_recording_range(
        path,
        rule_for(path),
        first,
        count,
        transcribe=transcribe,
        on_unit=on_unit,
        cancel=cancel or asyncio.Event(),
        idle=idle,
    )
    return outcome, handed


async def test_a_batch_of_a_recording_hands_each_minute_to_the_transcriber_as_a_contract_wav(
    tmp_path: Path,
) -> None:
    transcribe = _Transcriber()

    outcome, handed = await _recording(_canary_wav(tmp_path / "nota.wav", 130), 0, 10, transcribe)

    assert [index for index, _text, _confidence in handed] == [0, 1, 2]
    assert [text for _index, text, _confidence in handed] == [_crc_text(w) for w in transcribe.wavs]
    shapes = []
    for wav in transcribe.wavs:
        with wave.open(io.BytesIO(wav), "rb") as handle:
            shapes.append(
                (
                    handle.getframerate(),
                    handle.getnchannels(),
                    handle.getsampwidth(),
                    handle.getnframes(),
                )
            )
    assert shapes == [(_RATE, 1, 2, 60 * _RATE)] * 2 + [(_RATE, 1, 2, 10 * _RATE)]
    # The batch ended short of its ten minutes: the end of the recording is proven.
    assert outcome == RangeOutcome(units_total=3, units_read=3)


async def test_a_full_batch_does_not_claim_the_end_it_has_not_seen(tmp_path: Path) -> None:
    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130), 0, 3, _Transcriber()
    )

    assert len(handed) == 3
    assert (outcome.units_read, outcome.units_total) == (3, 3)  # the declared length, never more
    assert outcome.end_unproven  # but the batch was full: it has not seen the end


async def test_the_next_batch_starts_at_its_minute_and_a_batch_past_the_end_proves_it(
    tmp_path: Path,
) -> None:
    note = _canary_wav(tmp_path / "nota.wav", 130)
    transcribe = _Transcriber()

    outcome, handed = await _recording(note, 2, 5, transcribe)
    assert [index for index, _text, _confidence in handed] == [2]
    assert (outcome.units_read, outcome.units_total) == (1, 3)

    outcome, handed = await _recording(note, 3, 5, transcribe)
    assert handed == []
    assert outcome == RangeOutcome(units_total=3, units_read=0)
    assert len(transcribe.wavs) == 1  # nothing was heard the second time


async def test_what_the_queue_stages_equals_what_docs_add_reads_of_the_same_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same WAV bytes reach the same decode: batches of two minutes join into the transcript
    that ``media_pages`` (``docs add``) gives."""
    from server.memory import document_media  # noqa: PLC0415

    from server import stt  # noqa: PLC0415 - heavy; only this test fakes Whisper

    note = _canary_wav(tmp_path / "nota.wav", 250)  # five windows, the last of ten seconds
    monkeypatch.setattr(stt, "_get_model", object)
    monkeypatch.setattr(
        stt,
        "run_whisper",
        lambda _model, audio, _options, _hotwords: stt.Transcript(
            text=_crc_text(audio), confidence=None, clip_s=0.0, after_vad_s=0.0
        ),
    )
    docs_add = document_media.media_pages(note, progress=lambda _done, _total: None)

    staged: list[str] = []
    for first in (0, 2, 4):
        _outcome, handed = await _recording(note, first, 2, _Transcriber())
        staged += [text for _index, text, _confidence in handed]

    assert len(staged) == 5
    assert "\n".join(text for text in staged if text) == docs_add[0]


async def test_a_minute_with_no_speech_is_an_empty_unit_and_the_others_are_kept(
    tmp_path: Path,
) -> None:
    transcribe = _Transcriber(texts={1: ""})

    _outcome, handed = await _recording(_canary_wav(tmp_path / "nota.wav", 130), 0, 10, transcribe)

    assert [(index, bool(text)) for index, text, _confidence in handed] == [
        (0, True),
        (1, False),
        (2, True),
    ]


async def test_a_window_is_not_started_when_the_gate_is_busy(tmp_path: Path) -> None:
    transcribe = _Transcriber()
    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130), 0, 10, transcribe, idle=lambda: False
    )

    assert transcribe.wavs == []
    assert handed == []
    assert outcome.cancelled
    assert outcome.units_read == 0


async def test_a_turn_between_two_windows_stops_the_batch_after_the_first(tmp_path: Path) -> None:
    transcribe = _Transcriber()
    gate = _Idle(times=2)  # idle before and after the first window, busy before the second

    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130), 0, 10, transcribe, idle=gate
    )

    assert [index for index, _text, _confidence in handed] == [0]
    assert len(transcribe.wavs) == 1
    assert (outcome.cancelled, outcome.units_read) == (True, 1)
    assert outcome.units_total == 3  # the end the child saw is still known


async def test_a_turn_during_a_window_drops_that_window_and_stops_the_batch(
    tmp_path: Path,
) -> None:
    cancel = asyncio.Event()
    transcribe = _Transcriber(hook=lambda position: cancel.set() if position == 1 else None)

    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130), 0, 10, transcribe, cancel=cancel
    )

    assert [index for index, _text, _confidence in handed] == [
        0
    ]  # window 1 was heard, then dropped
    assert len(transcribe.wavs) == 2
    assert (outcome.cancelled, outcome.units_read) == (True, 1)


async def test_a_cancel_before_the_batch_starts_reads_nothing(tmp_path: Path) -> None:
    cancel = asyncio.Event()
    cancel.set()
    transcribe = _Transcriber()

    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 70), 0, 2, transcribe, cancel=cancel
    )

    assert (outcome, handed, transcribe.wavs) == (RangeOutcome(cancelled=True), [], [])


async def test_no_window_is_kept_once_its_unit_is_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[document_range_media._Windows] = []
    real = document_range_media._Windows

    def remember() -> document_range_media._Windows:
        windows = real()
        kept.append(windows)
        return windows

    monkeypatch.setattr(document_range_media, "_Windows", remember)
    note = _canary_wav(tmp_path / "nota.wav", 130)
    held_while_staging: list[int] = []

    async def on_unit(_index: int, _text: str, _confidence: float | None) -> None:
        held_while_staging.append(sum(map(len, kept[0].pcm)))

    await read_recording_range(
        note,
        rule_for(note),
        0,
        10,
        transcribe=_Transcriber(),
        on_unit=on_unit,
        cancel=asyncio.Event(),
        idle=lambda: True,
    )

    # A window is released as it is taken to be heard: what is held only shrinks, to nothing.
    assert held_while_staging == [_WINDOW_BYTES + 10 * _RATE * 2, 10 * _RATE * 2, 0]
    assert kept[0].pcm == []
    assert [path.name for path in tmp_path.iterdir()] == ["nota.wav"]  # no window on disk


async def test_a_failure_of_the_transcriber_is_ours_and_keeps_the_units_already_staged(
    tmp_path: Path,
) -> None:
    handed: _Handed = []

    async def on_unit(index: int, text: str, confidence: float | None) -> None:
        handed.append((index, text, confidence))

    note = _canary_wav(tmp_path / "nota.wav", 130)
    with pytest.raises(RuntimeError, match="canario"):
        await read_recording_range(
            note,
            rule_for(note),
            0,
            10,
            transcribe=_Transcriber(fail_at=1),
            on_unit=on_unit,
            cancel=asyncio.Event(),
            idle=lambda: True,
        )

    assert [index for index, _text, _confidence in handed] == [0]


@pytest.mark.parametrize("first, count", [(-1, 5), (0, 0), (0, -1)])
async def test_a_recording_range_that_starts_below_zero_or_counts_nothing_is_an_error(
    tmp_path: Path, first: int, count: int
) -> None:
    with pytest.raises(ValueError, match="range"):
        await _recording(_canary_wav(tmp_path / "nota.wav", 2), first, count, _Transcriber())


async def test_only_a_recording_is_read_by_windows() -> None:
    with pytest.raises(ValueError, match="recording"):
        await _recording(_GUIDE_PDF, 0, 1, _Transcriber())


async def test_a_file_that_is_not_what_its_extension_says_is_refused_before_any_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_range_child(monkeypatch, "sys.exit(0)\n")
    fake = tmp_path / "texto.mp3"
    fake.write_text("solo texto, no es audio\n" * 50, encoding="utf-8")
    transcribe = _Transcriber()

    outcome, _handed = await _recording(fake, 0, 2, transcribe)

    assert outcome.refusal == _NOT_WHAT_IT_SAYS
    assert asked == []
    assert transcribe.wavs == []


async def test_a_child_that_cannot_be_started_is_the_machine_s_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_room(*_args: object, **_kwargs: object) -> object:
        raise OSError("sin memoria")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_room)
    transcribe = _Transcriber()

    outcome, _handed = await _recording(_canary_wav(tmp_path / "nota.wav", 70), 0, 2, transcribe)

    assert outcome.unavailable
    assert outcome.refusal is None
    assert transcribe.wavs == []


async def test_a_child_that_dies_mid_batch_names_the_minute_and_nothing_is_heard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, _WINDOW_SAY + "PR(0, 9)\nW(0)\nPR(1, 9)\nsys.exit(3)\n")
    transcribe = _Transcriber()

    outcome, handed = await _recording(_fake_file(tmp_path, "wav"), 0, 5, transcribe)

    assert outcome.refusal == _REFUSED_READING
    assert outcome.failed_unit == 1  # the unit after the last window it handed over
    assert (handed, transcribe.wavs) == ([], [])  # a failed batch hears nothing
    assert outcome.units_read == 0


@pytest.mark.parametrize(
    "unit",
    [
        "U(0, 'esto no es base64!')",
        "U(0, '')",
        "W(0, 3201)",  # not a whole number of int16 samples
        "W(0, 2 * 960000 + 2)",  # more than a window
        "U(1, 'AAAA')",  # not the minute the batch is up to
        "U(0, base64.b64encode(bytes(3200)).decode(), 0.5)",  # a window has no confidence
    ],
)
async def test_a_window_that_is_not_what_the_protocol_says_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: str
) -> None:
    _fake_range_child(monkeypatch, _WINDOW_SAY + f"PR(0, 9)\n{unit}\nPR(1, 9)\n")
    transcribe = _Transcriber()

    outcome, handed = await _recording(_fake_file(tmp_path, "wav"), 0, 5, transcribe)

    assert outcome.refusal == _REFUSED_READING
    assert (handed, transcribe.wavs) == ([], [])


async def test_the_total_a_child_reports_is_an_estimate_so_a_window_past_it_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, _WINDOW_SAY + "PR(0, 1)\nW(0)\nPR(1, 1)\nW(1)\nPR(1, 1)\n")

    outcome, handed = await _recording(_fake_file(tmp_path, "wav"), 0, 5, _Transcriber())

    assert [index for index, _text, _confidence in handed] == [0, 1]
    assert outcome.units_total == 2


def test_the_window_line_cap_fits_one_window_with_margin_and_stays_below_a_page() -> None:
    line = 4 * -(-_WINDOW_BYTES // 3) + len(
        ' unit {"index": 59, "text": "", "confidence": null, "ocr": false}'
    )

    assert line < document_range_media.MAX_WINDOW_BYTES < document_range.MAX_PAGE_BYTES
    assert 1.1 * line > document_range_media.MAX_WINDOW_BYTES  # a margin, not a loophole


async def test_a_window_line_over_its_cap_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over = document_range_media.MAX_WINDOW_BYTES + 10
    _fake_range_child(monkeypatch, f"PR(0, 9)\nU(0, 'A' * {over})\nPR(1, 9)\n")

    outcome, handed = await _recording(_fake_file(tmp_path, "wav"), 0, 5, _Transcriber())

    assert outcome.refusal == _REFUSED_READING
    assert handed == []


async def test_a_busy_gate_during_a_window_drops_it_even_before_the_cancel_event_is_set(
    tmp_path: Path,
) -> None:
    """The gate's flag flips before the worker's watcher task sets the cancel event."""
    busy = False

    def turn_arrives(position: int) -> None:
        nonlocal busy
        busy = busy or position == 0

    outcome, handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130),
        0,
        10,
        _Transcriber(hook=turn_arrives),
        idle=lambda: not busy,
    )

    assert handed == []
    assert (outcome.cancelled, outcome.units_read) == (True, 0)


async def test_the_total_does_not_change_once_the_length_is_known(tmp_path: Path) -> None:
    """Two minutes read in batches of two: the declared length is right, and nothing flips it."""
    note = _canary_wav(tmp_path / "nota.wav", 120)

    first, _handed = await _recording(note, 0, 2, _Transcriber())
    second, _handed = await _recording(note, 2, 2, _Transcriber())

    assert (first.units_total, first.end_unproven) == (2, True)  # full: the end is not proven
    assert (second.units_total, second.end_unproven) == (2, False)  # the same total, now proven
    assert second.units_read == 0


async def test_a_batch_that_ends_short_proves_the_end_and_says_the_length(tmp_path: Path) -> None:
    outcome, _handed = await _recording(
        _canary_wav(tmp_path / "nota.wav", 130), 0, 10, _Transcriber()
    )

    assert (outcome.units_total, outcome.end_unproven) == (3, False)


def test_the_windows_never_show_the_audio_in_their_repr() -> None:
    windows = document_range_media._Windows(pcm=[b"zzcanaryzz" * 4])

    assert "zzcanaryzz" not in repr(windows)


@pytest.mark.parametrize(
    "function",
    [
        document_range_media._Windows.take,
        document_range_media._Windows.__call__,
        document_range_media._hear,
        read_recording_range,
    ],
)
def test_every_function_that_touches_window_bytes_states_the_audio_contract(
    function: Callable[..., object],
) -> None:
    doc = function.__doc__ or ""

    assert "16 kHz" in doc
    assert "mono" in doc
    assert "int16" in doc
