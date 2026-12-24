"""Whisper prompt-echo guard (Plan 0056, Task 5; Plan 0055 decision D-4)."""

import pytest
from server.stt import is_prompt_echo, is_wordless

from server import stt

_PROMPT = "Conversación con un robot doméstico llamado Iroko."


@pytest.mark.unit
@pytest.mark.parametrize(
    "transcript",
    [
        _PROMPT,
        "conversacion con un robot domestico llamado iroko",
        "Conversación con un robot doméstico",
        f"{_PROMPT} {_PROMPT}",
    ],
)
def test_the_prompt_or_part_of_it_is_an_echo(transcript: str) -> None:
    assert is_prompt_echo(transcript, _PROMPT) is True


@pytest.mark.unit
@pytest.mark.parametrize(
    "transcript",
    [
        "",
        "Iroko",
        "Hola Iroko",
        "robot doméstico",
        "un robot doméstico",
        "Conversación con un robot",
        "Hola Iroko, ¿cómo estás hoy?",
        f"{_PROMPT}, apaga la luz de la sala",
    ],
)
def test_ordinary_speech_is_not_treated_as_an_echo(transcript: str) -> None:
    """Four of the prompt's seven words or fewer, or anything longer, passes through."""
    assert is_prompt_echo(transcript, _PROMPT) is False


@pytest.mark.unit
def test_a_short_prompt_never_triggers_the_guard() -> None:
    """A one- or two-word prompt is a name or a greeting a user may really say."""
    assert is_prompt_echo("Iroko", "Iroko") is False
    assert is_prompt_echo("Hola Iroko", "Hola Iroko") is False


@pytest.mark.unit
def test_a_three_word_prompt_echoed_exactly_is_discarded() -> None:
    assert is_prompt_echo("Habla con Iroko", "Habla con Iroko") is True


@pytest.mark.unit
def test_documented_limit_five_consecutive_prompt_words_are_discarded() -> None:
    """ACCEPTED FALSE POSITIVE (Plan 0056 D-1): the guard is a heuristic.

    A user who says five or more consecutive words of the prompt, verbatim, is
    discarded like an echo. Nobody says that sentence by chance, and the cost is a
    "no speech understood" turn, never a wrong answer.
    """
    assert is_prompt_echo("Un robot doméstico llamado Iroko", _PROMPT) is True


@pytest.mark.unit
def test_there_is_no_echo_without_a_prompt() -> None:
    assert is_prompt_echo("algo largo aquí", None) is False
    assert is_prompt_echo("algo largo aquí", "") is False


# faster-whisper hands the decoder the hotwords BEFORE the initial prompt, so on a noise clip
# the echo can be "hotwords + prompt" (seen on the owner's laptop, Plan 0074 run).
_HOTWORDS = "Iroko apagar encender"


@pytest.mark.unit
@pytest.mark.parametrize(
    "transcript",
    [
        f"{_HOTWORDS} {_PROMPT}",
        "Iroko, apagar, encender. Conversación con un robot doméstico llamado Iroko.",
        "iroko apagar encender conversacion con un robot domestico llamado iroko",
        "Iroko apagar encender Conversación con un robot doméstico",
        f"Iroko apagar encender Canario {_PROMPT}",
    ],
)
def test_hotwords_followed_by_the_prompt_is_an_echo(transcript: str) -> None:
    hotwords = "Iroko apagar encender Canario" if "Canario" in transcript else _HOTWORDS
    assert is_prompt_echo(transcript, _PROMPT, hotwords) is True


@pytest.mark.unit
def test_the_hotwords_argument_is_what_catches_the_combined_echo() -> None:
    """Without the hotwords the same text is not a part of the prompt, so it passes through."""
    assert is_prompt_echo(f"{_HOTWORDS} {_PROMPT}", _PROMPT) is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "transcript",
    [
        "Iroko apagar encender",
        "Iroko, apaga la luz",
        "Enciende la luz, Iroko",
        "Iroko apagar la luz de la sala",
        f"{_HOTWORDS} y además apaga la luz de la sala",
    ],
)
def test_ordinary_speech_is_not_an_echo_even_with_hotwords(transcript: str) -> None:
    assert is_prompt_echo(transcript, _PROMPT, _HOTWORDS) is False


@pytest.mark.unit
def test_the_prompt_alone_is_still_an_echo_when_hotwords_are_set() -> None:
    assert is_prompt_echo(_PROMPT, _PROMPT, _HOTWORDS) is True


@pytest.mark.unit
def test_transcribe_sync_discards_the_combined_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(f"{_HOTWORDS} {_PROMPT}"))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    assert stt._transcribe_sync(b"\x00" * 64, _HOTWORDS) == ""


class _Segment:
    def __init__(self, text: str) -> None:
        self.text = text
        self.start = 0.0
        self.end = 1.0
        self.avg_logprob = -0.5
        self.no_speech_prob = 0.1
        self.temperature = 0.0
        # The fields of faster-whisper's Segment that the clip confidence reads (Plan 0069).
        self.tokens = [0]
        self.compression_ratio = 1.0


class _Info:
    language = "es"
    language_probability = 1.0
    duration = 1.3
    duration_after_vad = 1.0


class _FakeModel:
    def __init__(self, text: str) -> None:
        self._text = text

    def transcribe(self, *_args: object, **_kwargs: object) -> tuple[list[_Segment], _Info]:
        return [_Segment(self._text)], _Info()


@pytest.mark.unit
@pytest.mark.parametrize(
    "heard, expected",
    [(_PROMPT, ""), ("Enciende la luz de la sala", "Enciende la luz de la sala")],
)
def test_transcribe_sync_discards_only_an_echo(
    monkeypatch: pytest.MonkeyPatch, heard: str, expected: str
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(heard))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    assert stt._transcribe_sync(b"\x00" * 64, None) == expected


@pytest.mark.unit
def test_the_discard_is_logged_without_the_transcript(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(_PROMPT))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    with caplog.at_level("WARNING", logger="server.stt"):
        stt._transcribe_sync(b"\x00" * 64, None)

    assert "discarded" in caplog.text
    assert "robot" not in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "heard",
    [
        "Subtítulos por la comunidad de Amara.org",
        "subtítulos realizados por la comunidad de amara.org.",
        "  ¡Subtítulos por la comunidad de Amara.org! ",
    ],
)
def test_a_known_subtitle_hallucination_is_discarded_as_silence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, heard: str
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(heard))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    with caplog.at_level("WARNING", logger="server.stt"):
        assert stt._transcribe_sync(b"\x00" * 64, None) == ""

    assert "known Whisper hallucination" in caplog.text
    assert "Amara" not in caplog.text  # the transcript itself is never logged


@pytest.mark.unit
@pytest.mark.parametrize(
    "heard",
    ["Pon los subtítulos en la tele", "Amara me llamó ayer", "Quiero ver una comunidad de vecinos"],
)
def test_ordinary_speech_that_shares_words_with_the_hallucination_is_kept(
    monkeypatch: pytest.MonkeyPatch, heard: str
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(heard))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    assert stt._transcribe_sync(b"\x00" * 64, None) == heard


@pytest.mark.unit
@pytest.mark.parametrize(
    "heard",
    [
        "La cámara organiza la fiesta",
        "Enciende la cámara. Organiza mis tareas",
        "Amara organiza la mesa",
    ],
)
def test_the_hallucination_guard_matches_whole_words_only(
    monkeypatch: pytest.MonkeyPatch, heard: str
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(heard))
    monkeypatch.setattr(stt.settings, "whisper_initial_prompt", _PROMPT)

    assert stt._transcribe_sync(b"\x00" * 64, None) == heard


# A clip of house noise came back as 223 inverted exclamation marks and reached the model
# (Plan 0093's hardware sitting, F-13).
_NOISE = "¡" * 223


@pytest.mark.unit
@pytest.mark.parametrize("transcript", [_NOISE, "... ?", "♪♪", " _ "])
def test_a_transcript_with_no_letter_and_no_digit_is_wordless(transcript: str) -> None:
    assert is_wordless(transcript) is True


@pytest.mark.unit
@pytest.mark.parametrize("transcript", ["sí", "5", "¡Ay!", "", "   "])
def test_a_short_answer_or_an_empty_transcript_is_not_wordless(transcript: str) -> None:
    """An empty transcript has its own path; «sí» and «5» are answers."""
    assert is_wordless(transcript) is False


@pytest.mark.unit
@pytest.mark.parametrize("unclear_under", [None, 0.0])
def test_a_wordless_transcript_is_silence_even_when_whisper_doubts_it(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unclear_under: float | None,
) -> None:
    monkeypatch.setattr(stt, "_get_model", lambda: _FakeModel(_NOISE))
    monkeypatch.setattr(stt.settings, "whisper_unclear_logprob", unclear_under)

    with caplog.at_level("WARNING", logger="server.stt"):
        assert stt._transcribe_sync(b"\x00" * 64, None) == ""

    assert "223" in caplog.text
    assert "¡" not in caplog.text
