"""Shared pytest fixtures for the omnibotpipec test suite."""

from collections.abc import AsyncGenerator, Generator
import io
import logging
from pathlib import Path
from unittest.mock import AsyncMock
import wave

from fastapi.testclient import TestClient
import httpx
import numpy as np
import pytest
from robot.conversation_log import CONVERSATION_LOGGER_NAME as ROBOT_CONVERSATION_LOGGER
from server.cognition.owner_authentication import owner_unlock_service
from server.conversation_log import CONVERSATION_LOGGER_NAME as SERVER_CONVERSATION_LOGGER
from server.main import app
from server.memory import candidates, continuity
from server.memory.candidate_limits import limiter as candidate_limiter
from server.resources import AppResources
from server.settings import Settings, settings


@pytest.fixture(autouse=True)
def _continuity_session_empty() -> Generator[None, None, None]:
    """Start and finish every test with an empty short-term session (ADR 0020).

    The session is one process-wide slot, so a test that leaves a person in it would
    otherwise hand that person's history to the next test in the same worker.
    """
    continuity.reset()
    yield
    continuity.reset()


@pytest.fixture(autouse=True)
def _candidate_extraction_limiter_idle() -> Generator[None, None, None]:
    """Start and finish every test with an idle extraction limiter (ADR 0021).

    The limiter is process-wide (one extraction at a time, so many per hour), so a test that
    leaves a slot taken or an hour spent would otherwise fail the next test of its worker.
    """
    candidate_limiter.reset()
    yield
    candidate_limiter.reset()


_CANDIDATE_LIMITS = (
    "memory_candidate_ttl_seconds",
    "memory_candidate_max_live",
    "memory_candidate_value_max_chars",
    "memory_candidate_max_offers",
    "memory_candidate_answer_seconds",
    "memory_candidate_extractions_per_hour",
)


@pytest.fixture(autouse=True)
def _memory_candidate_limits_at_their_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the candidate limits at the ADR's defaults, not a developer's `.env`.

    A test that needs another limit sets it itself.
    """
    for name in _CANDIDATE_LIMITS:
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)


@pytest.fixture(autouse=True)
def _candidate_checkpoint_not_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no write-ahead-log checkpoint owed by an earlier test (ADR 0021).

    The owed-checkpoint flag is process-wide; a test that leaves it set would make the next
    test of its worker run a checkpoint it never asked for.
    """
    monkeypatch.setattr(candidates, "_checkpoint_pending", False)


@pytest.fixture(autouse=True)
def _memory_candidates_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the candidate kill-switch off (ADR 0021).

    A developer's `.env` may switch candidates on; without this pin a test that never asked for
    them would schedule proposals. A test that wants them sets the flag itself.
    """
    monkeypatch.setattr(settings, "memory_candidates_enabled", False)


@pytest.fixture(autouse=True)
def _profile_card_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the profile card off (ADR 0026), like the candidate switch.

    A developer's `.env` may switch the card on; without this pin a test that never asked for it
    would read the card. A test that wants it sets the flag itself.
    """
    monkeypatch.setattr(settings, "profile_card_enabled", False)


@pytest.fixture(autouse=True)
def _conversation_record_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the conversation record and the diary off (ADR 0027).

    A developer's `.env` may switch them on; without this pin a test that never asked for them
    would schedule captures. A test that wants them sets the flags itself.
    """
    monkeypatch.setattr(settings, "conversation_record_enabled", False)
    monkeypatch.setattr(settings, "conversation_episodes_enabled", False)
    # Recall (ADR 0028) rides on the record: off with it, for the same reason.
    monkeypatch.setattr(settings, "recall_enabled", False)


_BACKUP_SETTINGS = (
    "backup_enabled",
    "backup_repository",
    "backup_password_file",
    "restic_executable",
)
# A `Settings` a test builds itself reads the environment before `.env`, so these hide the
# developer's lines there too; an empty path is read as unset.
_NO_BACKUP_ENVIRONMENT = {
    "BACKUP_ENABLED": "false",
    "BACKUP_REPOSITORY": "",
    "BACKUP_PASSWORD_FILE": "",
    "RESTIC_EXECUTABLE": "restic",
}


@pytest.fixture(autouse=True)
def _backups_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the backups off and unconfigured (Plan 0097).

    A developer's `.env` may name the real drive; no test may reach it. A test of the backups
    points the settings at its own temporary home.
    """
    for name in _BACKUP_SETTINGS:
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    for variable, value in _NO_BACKUP_ENVIRONMENT.items():
        monkeypatch.setenv(variable, value)


@pytest.fixture(autouse=True)
def _leftover_staging_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a test that enters the lifespan from removing anything in the real data folder.

    The server removes a leftover staging folder at every start (Plan 0097). A test of that
    removal puts the real function back, over a temporary data folder.
    """
    monkeypatch.setattr("server.main.remove_leftover_staging", AsyncMock())
    # The same start looks at the lock and the progress of a restore in that folder.
    monkeypatch.setattr("server.main.start_refusal", lambda: None)


@pytest.fixture(autouse=True)
def _reading_engine_vlm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the vision model as the reader (ADR 0041 decision 1).

    The default reader is the OCR, which loads real models; the reading tests double the vision
    model's HTTP call instead. A test of the OCR sets ``rapidocr`` itself, with a fake engine.
    """
    monkeypatch.setattr(settings, "reading_engine", "vlm")


@pytest.fixture(autouse=True)
def _ollama_probe_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with the start-up Ollama probe stubbed out (Plan 0064).

    Any test that enters the lifespan would otherwise do a real ``GET /api/tags`` against
    ``localhost:11434``; the suite must be offline and deterministic. A test of the probe
    wiring replaces this stub with its own.
    """
    monkeypatch.setattr("server.main.probe_ollama", AsyncMock(return_value=True))


@pytest.fixture(autouse=True)
def _conversation_text_logs_off() -> None:
    """Start every test with both opt-in conversation loggers disabled (Plan 0052).

    `logging.config.dictConfig` — run by every `create_app()` — sets
    `disabled = False` on each existing logger it does not configure. That would
    silently enable the robot's logger in the same process and put household text
    into the privacy sentinels' captured logs. Production never mixes the two
    packages in one process; the test suite does.
    """
    for name in (SERVER_CONVERSATION_LOGGER, ROBOT_CONVERSATION_LOGGER):
        logging.getLogger(name).disabled = True


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    """Return a synchronous FastAPI test client.

    Does NOT enter the lifespan context — Whisper/Piper stay unloaded.
    Memory is disabled to avoid DB dependency in pipeline-only tests.

    Plan 0039: routers now depend on `request.app.state.resources`
    (`ResourcesDep`), which the real lifespan sets — since that lifespan
    never runs here, this fixture assigns a lightweight `AppResources`
    itself (a real, unconnected `httpx.AsyncClient`) so endpoint tests keep
    working without paying for full startup.

    Function-scoped on purpose (Plan 0032): it mutates the `settings`
    singleton, so a session-scoped fixture would leave `memory_enabled`
    flipped for every later test and let one test's captured logs bleed into
    another's assertions. Constructing `TestClient` is cheap because the
    lifespan never runs.
    """
    original = settings.memory_enabled
    settings.memory_enabled = False  # type: ignore[misc]  # runtime override
    app.state.resources = AppResources(
        http_client=httpx.AsyncClient(), owner_unlock_service=owner_unlock_service
    )
    yield TestClient(app)  # type: ignore[misc]
    settings.memory_enabled = original  # type: ignore[misc]  # restore


@pytest.fixture
async def http_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """Return a real, unconnected httpx.AsyncClient for injected-client tests.

    Plan 0039: production code no longer constructs its own
    `httpx.AsyncClient` — call sites take one as a parameter. Tests that
    exercise a mocked backend (`monkeypatch` on the function actually making
    the network call) need a real client instance to pass through, never one
    that itself talks to the network.
    """
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture(scope="session")
def silence_wav_bytes() -> bytes:
    """Return a 1-second silent WAV at 16kHz mono int16.

    Useful for tests that exercise the audio-ingest path without needing
    real speech content.
    """
    samples = np.zeros(16_000, dtype=np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


@pytest.fixture(scope="session")
def piper_voice_path() -> Path:
    """Return the path to the default Piper voice model (es_MX-ald-medium).

    Skips the test if the model is not downloaded on this machine.
    """
    path = Path("models") / "piper" / "es_MX-ald-medium.onnx"
    if not path.exists():
        pytest.skip(f"Piper voice model not found at {path}")
    return path
