"""What a new installation has switched on, and what consent still holds back (Plan 0097).

The suite pins the memory switches off (``tests/conftest.py``), so these tests build the code's own
settings, with no ``.env`` and no variable of the machine. Audio is generated in code (WAV, 16 000 Hz,
mono, int16); face detection, the voice embedding, the synthesizer, the transcript and the model are
doubles; the routes, the policy, the writers, the diary job and the database are real. Every name and
value is an invented canary.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
import io
import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
import wave

import cv2
from httpx import ASGITransport, AsyncClient
import numpy as np
from pydantic import SecretStr
import pytest
from server.cognition import (
    face_authentication as face_auth_module,
    speaker_authentication as speaker_auth_module,
)
from server.cognition.clock import utc_now
from server.cognition.owner_authentication import owner_unlock_service
from server.main import app
from server.memory import conversation_jobs
from server.memory.biometric_consent import grant_face_consent
from server.memory.conversation_consent import (
    CONVERSATION_NOTICE_VERSION,
    grant_conversation_consent,
)
from server.memory.voice_consent import grant_voice_consent
from server.personal_setup import PersonalSetupInput, apply_personal_setup
from server.resources import AppResources
from server.settings import Settings, settings
from server.vision.faces import DetectedFace, enroll_face
from server.voice.speaker_embedding import model_id
from server.voice.voiceprints import enroll_voiceprint

from server import db, stt, tts
from tests.support.fake_ollama import FakeOllama

_ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
_ON = (
    "memory_candidates_enabled",
    "profile_card_enabled",
    "conversation_record_enabled",
    "conversation_episodes_enabled",
    "recall_enabled",
    "occurred_time_enabled",
    "pending_topics_enabled",
    "sensitive_read_enabled",
    "alta_read_enabled",
    "documents_enabled",
    "document_queue_enabled",
)
# The owner's consent and the models come first; a backup needs the owner's password.
_OFF = (
    "document_uncued_enabled",
    "face_authentication_enabled",
    "speaker_authentication_enabled",
    "vision_enabled",
    "backup_enabled",
    "log_conversation_text",
)
# A taste (a candidate) and a plan for one day (a pending topic) in one turn.
_HEARD = "Me gusta el mate. Mañana voy al parque."
_FACE = np.eye(512, dtype=np.float32)[0]
_VOICE = np.eye(192, dtype=np.float32)[0]
_FRAME = cv2.imencode(".jpg", np.zeros((10, 10, 3), dtype=np.uint8))[1].tobytes()
_TABLES = {
    "record": "conversation_records",
    "episode": "conversation_episodes",
    "unit": "recall_units",
    "topic": "pending_topics",
    "candidate": "memory_candidates",
}


def _new_installation(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The settings of a machine with no ``.env`` and none of their variables."""
    for variable in list(os.environ):
        if variable.lower() in Settings.model_fields:
            monkeypatch.delenv(variable)
    return Settings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings' own argument


@pytest.mark.unit
def test_the_memory_is_on_in_a_new_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    built = _new_installation(monkeypatch)

    assert {name: getattr(built, name) for name in _ON} == dict.fromkeys(_ON, True)
    assert {name: getattr(built, name) for name in _OFF} == dict.fromkeys(_OFF, False)


@pytest.mark.unit
def test_the_env_example_keeps_the_switches_of_a_new_installation() -> None:
    """A new installation starts from a copy of ``.env.example``, which outranks the defaults."""
    lines = _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    written = dict(line.split("=", 1) for line in lines if "=" in line and line[0] != "#")

    expected = {name.upper(): "true" for name in _ON} | {name.upper(): "false" for name in _OFF}
    assert {name: written.get(name) for name in expected} == expected


def _tone_wav() -> bytes:
    """A 3 s tone: WAV, 16 000 Hz, mono, int16."""
    t = np.linspace(0.0, 3.0, 48_000, endpoint=False)
    samples = (8_000 * np.sin(2 * np.pi * 220 * t)).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(samples.tobytes())
    return buffer.getvalue()


# Any: the decoded JSON of one chat request.
def _taste(body: dict[str, Any]) -> str | None:
    """Answer the extractor with the taste of the turn; every other call gets the usual reply."""
    schema = body.get("format")
    if not isinstance(schema, dict) or "candidates" not in schema.get("properties", {}):
        return None
    return json.dumps(
        {"candidates": [{"predicate": "likes", "object": "el mate", "topic": "drink"}]}
    )


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """A new installation whose owner has an enrolled face; yields the owner's id.

    Face and voice authentication are the two switches the commissioning adds: without them no
    spoken turn identifies anybody. The conversation record does not ask for an identity (ADR
    0027): under the owner's consent it keeps a turn of anybody nearby.
    """
    built = _new_installation(monkeypatch)
    for name in Settings.model_fields:
        monkeypatch.setattr(settings, name, getattr(built, name))
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "defaults.db")
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "documents")
    monkeypatch.setattr(settings, "face_authentication_enabled", True)
    monkeypatch.setattr(settings, "speaker_authentication_enabled", True)
    face = DetectedFace(embedding=_FACE, score=0.9, width=200.0)
    monkeypatch.setattr(face_auth_module, "_detect_faces_default", AsyncMock(return_value=[face]))
    monkeypatch.setattr(speaker_auth_module, "embed_wav", AsyncMock(return_value=_VOICE))
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value=_HEARD))
    monkeypatch.setattr(tts, "synthesize", AsyncMock(return_value=("AAAA", 42)))
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    result = await apply_personal_setup(
        PersonalSetupInput(owner_name="Canary", child_names=(), pin=SecretStr("482173"))
    )
    await grant_face_consent(result.owner_entity_id)
    await enroll_face(result.owner_entity_id, _FACE, label="Canary")
    yield result.owner_entity_id
    await db.close_db()
    db._conn = None


async def _enrol_the_voice(owner_id: int) -> None:
    for _ in range(settings.speaker_min_reference_count):
        await enroll_voiceprint(owner_id, _VOICE, "owner", model_id())


async def _consent_to_the_voice(owner_id: int) -> None:
    await grant_voice_consent(owner_id)
    await _enrol_the_voice(owner_id)


async def _consent_to_the_conversation(owner_id: int) -> None:
    await grant_conversation_consent(
        owner_id, notice_version=CONVERSATION_NOTICE_VERSION, now=utc_now()
    )


async def _one_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """One spoken turn through ``/transcribe``, then a diary tick an hour later."""
    async with FakeOllama(reply="Qué rico.", answer=_taste) as ollama, AsyncClient() as http:
        monkeypatch.setattr(settings, "ollama_url", ollama.url)
        app.state.resources = AppResources(
            http_client=http, owner_unlock_service=owner_unlock_service
        )
        files = {
            "audio": ("a.wav", _tone_wav(), "audio/wav"),
            "frame": ("frame.jpg", _FRAME, "image/jpeg"),
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/transcribe", files=files)
        assert response.status_code == 200
        assert response.json()["llm_response"] == "Qué rico."
        await conversation_jobs.run_once(http, utc_now() + timedelta(hours=1))


async def _rows() -> dict[str, int]:
    counts = {}
    for name, table in _TABLES.items():
        cursor = await db.get_conn().execute(f"SELECT count(*) FROM {table}")  # noqa: S608 - literal
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None
        counts[name] = row[0]
    return counts


def _logged(caplog: pytest.LogCaptureFixture, event: str, field: str) -> list[object]:
    return [r.__dict__[field] for r in caplog.records if r.__dict__.get("event") == event]


@pytest.mark.integration
async def test_nothing_is_recorded_without_consent(
    owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    # The voiceprints are there, so what holds the voice back is the missing consent.
    await _enrol_the_voice(owner)

    await _one_turn(monkeypatch)

    assert await _rows() == dict.fromkeys(_TABLES, 0)
    # The turn knew who spoke and reached both writers, and each one refused.
    assert _logged(caplog, "speaker.verdict", "gate") == ["consent"]
    assert _logged(caplog, "conversation.capture", "outcome") == ["no_consent"]
    assert _logged(caplog, "memory.proposal", "reasons") == [["strong_unreachable"]]


@pytest.mark.integration
async def test_with_every_consent_the_same_turn_leaves_rows(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _consent_to_the_voice(owner)
    await _consent_to_the_conversation(owner)

    await _one_turn(monkeypatch)

    rows = await _rows()
    assert rows["record"] == 1
    assert rows["episode"] == 1
    assert rows["unit"] >= 1
    assert rows["topic"] == 1
    assert rows["candidate"] == 1


@pytest.mark.integration
async def test_a_taste_candidate_needs_face_and_voice_consent_not_the_conversation_one(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0021: a candidate waits to be asked about, under the two biometric consents."""
    await _consent_to_the_voice(owner)

    await _one_turn(monkeypatch)

    assert await _rows() == dict.fromkeys(_TABLES, 0) | {"candidate": 1}


@pytest.mark.integration
async def test_with_authentication_off_only_the_conversation_record_is_kept(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0027 (decisions 2 and 7): words of nobody identified are kept, and nothing is made of them."""
    await _consent_to_the_voice(owner)
    await _consent_to_the_conversation(owner)
    monkeypatch.setattr(settings, "face_authentication_enabled", False)
    monkeypatch.setattr(settings, "speaker_authentication_enabled", False)

    await _one_turn(monkeypatch)

    assert await _rows() == dict.fromkeys(_TABLES, 0) | {"record": 1}
    cursor = await db.get_conn().execute("SELECT verdict FROM conversation_turns")
    assert [row[0] for row in await cursor.fetchall()] == ["not_owner"]
    await cursor.close()
