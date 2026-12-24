"""The harness child: the product's own server with only the senses replaced (Plan 0097 D-8).

Started by ``scripts/harness_process.py``, never by hand against real data. ``prepare`` sets up
invented people with the real alta functions, ``serve`` is ``server.main.main`` (the start of
``just run-server``) and ``admin`` is ``iroko-admin``. Everything the server writes goes to the
harness folder, and a database outside it is refused (exit 2).

Replaced, and to be named in every report built on this:

* the transcript (``stt.transcribe``), face detection and the voice embedding report what
  ``senses.json`` says, and the synthesizer returns silence and keeps the text;
* the loading of those four senses' models (their preloads and warm-ups) does nothing.

Policy, audit, controller, writer, recall, background jobs, database and ``iroko-admin`` are the
product's. Two cadences are compressed so a run can wait for the jobs: the job interval and the
quiet period after a turn, both 1 s.

Audio contract of the synthesizer's answer: WAV · 16000 Hz · mono · int16.
"""

# The child imports `server` only after its environment points inside the harness folder.
# ruff: noqa: PLC0415

from __future__ import annotations

import argparse
import asyncio
import base64
import builtins
from datetime import datetime
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from typing import Final
import wave

import numpy as np
import time_machine

from scripts.harness_process import (
    DATABASE_NAME,
    REPO_ROOT,
    SAMPLE_RATE,
    SENSES_FILE,
    SPOKEN_FILE,
    HarnessPerson,
    Senses,
)

_REFUSED: Final = 2
_FACE_DIM: Final = 512
_UNKNOWN_VOICE: Final = "an unknown voice"  # no actor id holds a space
_SILENCE_SAMPLES: Final = SAMPLE_RATE // 10
#: The memory of a delivered robot (Plan 0097 Task 16), with face and voice.
_SWITCHES: Final = (
    "MEMORY_ENABLED",
    "MEMORY_CANDIDATES_ENABLED",
    "PROFILE_CARD_ENABLED",
    "CONVERSATION_RECORD_ENABLED",
    "CONVERSATION_EPISODES_ENABLED",
    "RECALL_ENABLED",
    "OCCURRED_TIME_ENABLED",
    "PENDING_TOPICS_ENABLED",
    "SENSITIVE_READ_ENABLED",
    "ALTA_READ_ENABLED",
    "DOCUMENTS_ENABLED",
    "DOCUMENT_QUEUE_ENABLED",
    "FACE_AUTHENTICATION_ENABLED",
    "SPEAKER_AUTHENTICATION_ENABLED",
)
_CADENCE: Final = {"CONVERSATION_JOB_INTERVAL_S": "1", "DOCUMENT_QUEUE_QUIET_S": "1"}


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="The process harness's child (Plan 0097).")
    parser.add_argument("mode", choices=("prepare", "serve", "admin"))
    parser.add_argument("--folder", type=Path, required=True)
    # Required: a default would point at the real server's Ollama or port.
    parser.add_argument("--ollama-url", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--database", default=DATABASE_NAME, help="resolved against the folder")
    parser.add_argument("--now", type=datetime.fromisoformat)
    return parser.parse_args(argv)


def _configure(args: argparse.Namespace, folder: Path) -> None:
    """Point every setting that names a place inside *folder*, before ``server`` is imported."""
    os.environ.update(
        {
            "BRAIN_DB_PATH": str(folder / args.database),
            "DOCUMENTS_DIR": str(folder / "documents"),
            "LOG_DIR": str(folder / "logs"),
            "MODELS_DIR": str(REPO_ROOT / "models"),
            "OLLAMA_URL": args.ollama_url,
            "SERVER_HOST": "127.0.0.1",
            "SERVER_PORT": args.port,
            **dict.fromkeys(_SWITCHES, "true"),
            **_CADENCE,
        }
    )
    # `Settings` reads `.env` from the working directory: here there is none.
    os.chdir(folder)


def _vector(actor: str, size: int) -> np.ndarray:
    """One person's fixed unit vector; two names give almost orthogonal ones."""
    seed = int.from_bytes(hashlib.sha256(actor.encode()).digest()[:8])
    vector = np.random.default_rng(seed).standard_normal(size).astype(np.float32)
    return vector / np.linalg.norm(vector)


def _silence_base64() -> str:
    """100 ms of silence: WAV · 16000 Hz · mono · int16, in base64."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(bytes(2 * _SILENCE_SAMPLES))
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _senses(folder: Path) -> Senses:
    data = json.loads((folder / SENSES_FILE).read_text(encoding="utf-8"))
    return Senses(text=data["text"], faces=tuple(data["faces"]), voice=data["voice"])


def _replace_senses(folder: Path) -> None:
    """Put the four senses in the place of the models; nothing else is touched.

    The audio they receive, and the one the synthesizer returns, keep the contract:
    WAV · 16000 Hz · mono · int16.
    """
    from server.cognition import face_authentication, speaker_authentication
    from server.vision import faces
    from server.voice import speaker_embedding
    from server.voice.voiceprints import VOICEPRINT_DIM

    from server import stt, tts

    silence = _silence_base64()

    async def transcribe(*_audio: object, **_options: object) -> str:
        return _senses(folder).text

    async def detect(*_image: object, **_options: object) -> list[faces.DetectedFace]:
        return [
            faces.DetectedFace(embedding=_vector(actor, _FACE_DIM), score=0.99, width=200.0)
            for actor in _senses(folder).faces
        ]

    async def embed(*_wav: object, **_options: object) -> np.ndarray:
        return _vector(_senses(folder).voice or _UNKNOWN_VOICE, VOICEPRINT_DIM)

    async def synthesize(text: str) -> tuple[str, int]:
        with (folder / SPOKEN_FILE).open("a", encoding="utf-8") as spoken:
            spoken.write(json.dumps(text) + "\n")
        return silence, 0

    async def warm_up() -> None:
        return None

    stt.transcribe = transcribe
    stt.preload = lambda: None
    stt.is_loaded = lambda: True
    tts.synthesize = synthesize
    tts.preload = lambda: None
    tts.is_loaded = lambda: True
    face_authentication._detect_faces_default = detect
    faces.warm_up = warm_up
    speaker_authentication.embed_wav = embed
    speaker_embedding.warm_up = warm_up


async def _prepare(people: list[HarnessPerson], pin: str) -> None:
    """Set up the owner and the guests with the functions the real alta uses."""
    from pydantic import SecretStr
    from server.cognition.clock import utc_now
    from server.cognition.identity import HouseholdRole
    from server.memory.conversation_consent import (
        CONVERSATION_NOTICE_VERSION,
        grant_conversation_consent,
    )
    from server.memory.declarative import upsert_entity
    from server.memory.household_authorization import assign_household_role
    from server.personal_setup import PersonalSetupInput, apply_personal_setup

    from server import db

    [owner] = [person for person in people if person.role == "owner"]
    await db.open_db()
    try:
        await db.run_migrations()
        result = await apply_personal_setup(
            PersonalSetupInput(owner_name=owner.name, child_names=(), pin=SecretStr(pin))
        )
        owner_id = result.owner_entity_id
        await grant_conversation_consent(
            owner_id, notice_version=CONVERSATION_NOTICE_VERSION, now=utc_now()
        )
        await _enrol(owner, owner_id)
        for guest in (person for person in people if person.role == "guest"):
            guest_id = await upsert_entity(name=guest.name, type="person")
            await assign_household_role(
                person_entity_id=guest_id, role=HouseholdRole.GUEST, grantor_entity_id=owner_id
            )
            await _enrol(guest, guest_id)
    finally:
        await db.close_db()


async def _enrol(person: HarnessPerson, entity_id: int) -> None:
    """Consent to face and voice, then enrol the vectors the senses will report."""
    from server.memory.biometric_consent import grant_face_consent
    from server.memory.voice_consent import grant_voice_consent
    from server.settings import settings
    from server.vision.faces import enroll_face
    from server.voice.speaker_embedding import model_id
    from server.voice.voiceprints import VOICEPRINT_DIM, enroll_voiceprint

    await grant_face_consent(entity_id)
    await grant_voice_consent(entity_id)
    await enroll_face(entity_id, _vector(person.actor_id, _FACE_DIM), person.name)
    voice = _vector(person.actor_id, VOICEPRINT_DIM)
    for _ in range(settings.speaker_min_reference_count):
        await enroll_voiceprint(entity_id, voice, person.name, model_id())


def _admin(argv: list[str], answers: list[str]) -> None:
    """Run ``iroko-admin`` with *answers* in place of the keyboard; exits with its code."""
    from server import admin_cli

    remaining = iter(answers)

    def answer(_prompt: str = "") -> str:
        try:
            return next(remaining)
        except StopIteration:
            raise EOFError("the harness has no answer left") from None

    builtins.input = answer  # type: ignore[assignment]  # the answers are the keyboard
    getpass.getpass = answer  # type: ignore[assignment]  # and the PIN's hidden one
    sys.argv = ["iroko-admin", *argv]
    admin_cli.main()


def main(argv: list[str]) -> int:
    """Run one mode over the harness folder.

    Args:
        argv: The child's arguments; what follows ``--`` belongs to ``iroko-admin``.

    Returns:
        The exit code; ``2`` for a database outside the folder.
    """
    split = argv.index("--") if "--" in argv else len(argv)
    args = _arguments(argv[:split])
    folder = args.folder.resolve()
    _configure(args, folder)
    if args.now is not None:
        time_machine.travel(args.now, tick=True).start()

    from server.settings import settings

    if not settings.brain_db_path.resolve().is_relative_to(folder):
        sys.stderr.write("harness: refused, the database is outside the harness folder\n")
        return _REFUSED
    match args.mode:
        case "prepare":
            payload = json.load(sys.stdin)
            people = [HarnessPerson(**person) for person in payload["people"]]
            asyncio.run(_prepare(people, payload["pin"]))
        case "serve":
            _replace_senses(folder)
            from server import main as server_main

            server_main.main()
        case "admin":
            _admin(argv[split + 1 :], json.load(sys.stdin)["answers"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
