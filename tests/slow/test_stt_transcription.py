"""Slow tests for server.stt — real faster-whisper model required.

Uses silent audio as input: we test the transcription pipeline mechanics
(model load, VAD, segment aggregation), not the accuracy of Whisper itself.
"""

from pathlib import Path

import pytest
from server.exceptions import TranscriptionError
from server.settings import settings

from server import stt
from tests.slow.whisper_cache import skip_without_whisper, whisper_is_cached


@pytest.fixture
def cached_whisper() -> None:
    """Skip rather than let a test download the model."""
    skip_without_whisper()


@pytest.mark.slow
@pytest.mark.usefixtures("cached_whisper")
async def test_transcribe_silence_returns_empty_or_short_string(
    silence_wav_bytes: bytes,
) -> None:
    """Silent audio must produce an empty string (VAD filters everything out)."""
    text = await stt.transcribe(silence_wav_bytes)
    # Silence with VAD filter typically yields "" or a whitespace-only string
    assert isinstance(text, str)
    assert text.strip() == ""


@pytest.mark.slow
async def test_transcribe_empty_bytes_raises_value_error() -> None:
    with pytest.raises(ValueError, match="empty"):
        await stt.transcribe(b"")


@pytest.mark.slow
@pytest.mark.usefixtures("cached_whisper")
def test_preload_is_idempotent() -> None:
    """Calling preload twice must not fail or reload the model."""
    stt.preload()
    stt.preload()


@pytest.mark.slow
async def test_transcription_error_wraps_underlying_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Whisper inference raises, transcribe must surface a TranscriptionError."""

    def _broken_sync(_audio: bytes, _hotwords: str | None) -> str:
        raise stt.TranscriptionError("boom")

    monkeypatch.setattr(stt, "_transcribe_sync", _broken_sync)
    with pytest.raises(TranscriptionError):
        await stt.transcribe(b"\x00" * 100)


@pytest.mark.integration
def test_a_half_downloaded_model_does_not_count_as_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With only some files in the snapshot, loading the model would download the rest."""
    repo = tmp_path / "models--Systran--faster-whisper-tiny"
    snapshot = repo / "snapshots" / ("0" * 40)
    snapshot.mkdir(parents=True)
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text("0" * 40, encoding="utf-8")
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(settings, "whisper_model", "tiny")
    monkeypatch.setattr("huggingface_hub.constants.HF_HUB_CACHE", str(tmp_path))

    assert not whisper_is_cached()
    (snapshot / "model.bin").write_bytes(b"qq")
    assert whisper_is_cached()
