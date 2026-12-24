"""Plan 0093 Task 6: one decode of a recording's window, shared by ``docs add`` and the queue.

Audio contract: WAV 16 kHz, mono, int16 (what the fake Whisper receives). Whisper is a fake: no
model loads. The same function serves the child of ``iroko-admin docs add`` and the server's own
executor, so the two read a window alike.
"""

from __future__ import annotations

import threading

import pytest

from server import stt

pytestmark = pytest.mark.unit

_HALLUCINATION = "Subtítulos por la comunidad de Amara.org"


class _FakeWhisper:
    """Stands in for ``stt.run_whisper``; keeps the options and hotwords it was given."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[bytes, stt.WhisperDecodeOptions, str | None]] = []
        self.thread: str | None = None

    def run(
        self, _model: object, audio: bytes, options: stt.WhisperDecodeOptions, hotwords: str | None
    ) -> stt.Transcript:
        self.thread = threading.current_thread().name
        self.calls.append((audio, options, hotwords))
        return stt.Transcript(text=self.text, confidence=None, clip_s=0.0, after_vad_s=0.0)


def test_a_window_is_decoded_without_the_conversation_prompt_or_hotwords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeWhisper("  linea canaria  ")
    monkeypatch.setattr(stt, "run_whisper", fake.run)

    text = stt.recording_window_text(object(), b"wav canario")  # type: ignore[arg-type]  # a fake model

    assert text == "linea canaria"
    audio, options, hotwords = fake.calls[0]
    assert (audio, hotwords, options.initial_prompt) == (b"wav canario", None, None)
    assert options == stt.replace(stt.decode_options(stt.settings), initial_prompt=None)


@pytest.mark.parametrize("heard", ["", "   ", _HALLUCINATION])
def test_a_window_with_nothing_or_a_known_hallucination_is_empty(
    monkeypatch: pytest.MonkeyPatch, heard: str
) -> None:
    monkeypatch.setattr(stt, "run_whisper", _FakeWhisper(heard).run)

    assert stt.recording_window_text(object(), b"wav") == ""  # type: ignore[arg-type]  # a fake model


@pytest.mark.parametrize("heard, expected", [("¡" * 223, ""), ("... ♪", ""), ("5", "5")])
def test_a_window_with_no_word_is_empty_and_a_number_is_kept(
    monkeypatch: pytest.MonkeyPatch, heard: str, expected: str
) -> None:
    monkeypatch.setattr(stt, "run_whisper", _FakeWhisper(heard).run)

    assert stt.recording_window_text(object(), b"wav") == expected  # type: ignore[arg-type]  # a fake model


async def test_the_async_window_runs_on_the_bounded_executor_with_the_loaded_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeWhisper("linea canaria")
    models: list[object] = []
    model = object()

    def get_model() -> object:
        models.append(model)
        return model

    monkeypatch.setattr(stt, "_get_model", get_model)
    monkeypatch.setattr(stt, "run_whisper", fake.run)

    text = await stt.transcribe_recording_window(b"wav canario")

    assert text == "linea canaria"
    assert models == [model]
    assert fake.thread is not None
    assert fake.thread != threading.current_thread().name
    assert fake.thread.startswith("ThreadPoolExecutor")  # stt's own executor, not the default one
    assert fake.calls[0][2] is None  # no hotwords on a recording


@pytest.mark.parametrize(
    "function",
    [stt.recording_window_text, stt._window_text_sync, stt.transcribe_recording_window],
)
def test_every_window_function_states_the_audio_contract(function: object) -> None:
    doc = getattr(function, "__doc__", None) or ""

    assert "16 kHz" in doc
    assert "mono" in doc
    assert "int16" in doc
