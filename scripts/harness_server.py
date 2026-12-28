"""The harness child: the product's own server with only the senses replaced (Plan 0097 D-8).

Started by ``scripts/harness_process.py``, never by hand against real data. ``prepare`` sets up
invented people with the real alta functions and closes a commissioning (the alta's record, so
the owner is asked as in a delivered robot), ``serve`` is ``server.main.main`` (the start of
``just run-server``), ``admin`` is ``iroko-admin`` and ``enrol`` enrols the people's faces and
voices again, which a restored backup does not hold. Everything the server writes goes to the
harness folder. Before ``server`` is imported, a folder or database that could be the
household's is refused (exit 2), and so is ``prepare`` over a database that already exists.

What is replaced (``REPLACED_SENSES``) and what is changed (``SWITCHES_ON``,
``COMPRESSED_CADENCES``, ``REDIRECTED_SETTINGS``) is listed in ``scripts/harness_protocol.py``,
to be named in every report built on this. Policy, audit, controller, writer, recall,
background jobs, database and ``iroko-admin`` are the product's.

Audio contract of the synthesizer's answer: WAV · 16000 Hz · mono · int16.
"""

# The child imports `server` only after its environment points inside the harness folder.
# ruff: noqa: PLC0415

from __future__ import annotations

import _thread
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
import signal
import sys
import threading
import time
from typing import Final
import wave

import numpy as np
import time_machine

from scripts.harness_protocol import (
    COMPRESSED_CADENCES,
    CTRL_C_FILE,
    DATABASE_NAME,
    MODEL_SETTINGS,
    REPO_ROOT,
    SAMPLE_RATE,
    SENSES_FILE,
    SPOKEN_FILE,
    SWITCHES_ON,
    UNUSED_ANSWERS_EXIT,
    BackupPaths,
    HarnessPerson,
    Senses,
    backup_refusal,
    folder_refusal,
)

_REFUSED: Final = 2
_FACE_DIM: Final = 512
_UNKNOWN_VOICE: Final = "an unknown voice"  # no actor id holds a space
_SILENCE_SAMPLES: Final = SAMPLE_RATE // 10


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="The process harness's child (Plan 0097).")
    parser.add_argument("mode", choices=("prepare", "serve", "admin", "enrol"))
    parser.add_argument("--folder", type=Path, required=True)
    # Required: a default would point at the real server's Ollama or port.
    parser.add_argument("--ollama-url", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--database", default=DATABASE_NAME, help="resolved against the folder")
    parser.add_argument("--now", type=datetime.fromisoformat)
    parser.add_argument("--product-cadences", action="store_true")
    parser.add_argument("--model", action="append", default=[], help="SETTING=name")
    parser.add_argument("--restic")
    parser.add_argument("--backup-repository", type=Path)
    parser.add_argument("--backup-password-file", type=Path)
    args = parser.parse_args(argv)
    args.model = dict(entry.split("=", 1) for entry in args.model)
    if unknown := set(args.model) - set(MODEL_SETTINGS):
        parser.error(f"--model is only for {', '.join(MODEL_SETTINGS)}: {sorted(unknown)}")
    given = (args.restic, args.backup_repository, args.backup_password_file)
    if any(given) and not all(given):
        parser.error("a backup needs --restic, --backup-repository and --backup-password-file")
    args.backup = BackupPaths(*given) if all(given) else None
    return args


def _configure(args: argparse.Namespace, folder: Path) -> None:
    """Point every setting that names a place inside *folder*, before ``server`` is imported."""
    os.environ.update(  # the keys are REDIRECTED_SETTINGS
        {
            "BRAIN_DB_PATH": str(folder / args.database),
            "DOCUMENTS_DIR": str(folder / "documents"),
            "LOG_DIR": str(folder / "logs"),
            "MODELS_DIR": str(REPO_ROOT / "models"),
            "OLLAMA_URL": args.ollama_url,
            "SERVER_HOST": "127.0.0.1",
            "SERVER_PORT": args.port,
        }
    )
    os.environ.update(dict.fromkeys(SWITCHES_ON, "true"))
    os.environ.update(args.model)
    if args.backup is not None:  # the keys are BACKUP_SETTINGS
        os.environ.update(
            {
                "RESTIC_EXECUTABLE": args.backup.restic,
                "BACKUP_REPOSITORY": str(args.backup.repository),
                "BACKUP_PASSWORD_FILE": str(args.backup.password_file),
            }
        )
    if not args.product_cadences:
        os.environ.update({c.setting: str(c.used) for c in COMPRESSED_CADENCES})
    # `Settings` reads `.env` from the working directory: the harness folder holds none.
    os.chdir(folder)


def _refusal(args: argparse.Namespace, folder: Path) -> str | None:
    """Why this run may not go on; asked before anything of ``server`` is imported."""
    database = folder / args.database
    if reason := folder_refusal(folder, database):
        return reason
    if args.backup is not None and (reason := backup_refusal(folder, args.backup)):
        return reason
    if args.mode == "prepare" and database.exists():
        return "prepare makes a new database, and there is one already"
    return None


def _listen_for_ctrl_c(folder: Path) -> None:
    """Raise SIGINT in the main thread whenever the parent asks (Windows, see ``ctrl_c``)."""
    request = folder / CTRL_C_FILE
    request.unlink(missing_ok=True)

    def watch() -> None:
        while True:
            # Removed first, so one request is one signal. Windows refuses while the
            # parent's `touch()` still holds the file: the next poll takes it.
            try:
                request.unlink()
            except (FileNotFoundError, PermissionError):
                pass
            else:
                _thread.interrupt_main(signal.SIGINT)  # what the console's Ctrl+C does
            time.sleep(0.05)

    threading.Thread(target=watch, name="harness-ctrl-c", daemon=True).start()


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
    from server.memory.commissioning import (
        CommissioningInput,
        ConfirmationMode,
        DiskEncryption,
        InterviewerRole,
        close_commissioning,
        open_commissioning,
    )
    from server.memory.conversation_consent import (
        CONVERSATION_NOTICE_VERSION,
        grant_conversation_consent,
    )
    from server.memory.declarative import upsert_entity
    from server.memory.household_authorization import assign_household_role
    from server.personal_setup import PersonalSetupInput, apply_personal_setup
    from server.timestamps import instant_text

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
        alta = await open_commissioning(
            CommissioningInput(
                interviewer_label="Canary Builder",
                interviewer_role=InterviewerRole.BUILDER,
                confirmation_mode=ConfirmationMode.BUILDER_IS_OWNER,
                disk_encryption=DiskEncryption.UNKNOWN,
            ),
            started_at=instant_text(utc_now()),
        )
        await close_commissioning(alta.id, instant_text(utc_now()))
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


async def _enrol_again(people: list[HarnessPerson]) -> None:
    """Enrol the faces and voices of people a restored database already holds."""
    from server.memory.declarative import upsert_entity

    from server import db

    await db.open_db()
    try:
        for person in people:
            await _enrol(person, await upsert_entity(name=person.name, type="person"))
    finally:
        await db.close_db()


def _admin(argv: list[str], answers: list[str]) -> int:
    """Run ``iroko-admin`` with *answers* in place of the keyboard.

    Returns:
        Its exit code, or ``UNUSED_ANSWERS_EXIT`` when it did not ask for every answer.
    """
    from server import admin_cli

    remaining = list(answers)

    def answer(_prompt: str = "") -> str:
        if not remaining:
            raise EOFError("the harness has no answer left")
        return remaining.pop(0)

    builtins.input = answer  # type: ignore[assignment]  # the answers are the keyboard
    getpass.getpass = answer  # type: ignore[assignment]  # and the PIN's hidden one
    sys.argv = ["iroko-admin", *argv]
    code = 0
    try:
        admin_cli.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    if remaining:
        sys.stderr.write(f"harness: iroko-admin exited {code}, {len(remaining)} answers unused\n")
        return UNUSED_ANSWERS_EXIT
    return code


def main(argv: list[str]) -> int:
    """Run one mode over the harness folder.

    Args:
        argv: The child's arguments; what follows ``--`` belongs to ``iroko-admin``.

    Returns:
        The exit code; ``2`` when the run is refused.
    """
    split = argv.index("--") if "--" in argv else len(argv)
    args = _arguments(argv[:split])
    folder = args.folder.resolve()
    if reason := _refusal(args, folder):
        sys.stderr.write(f"harness: refused, {reason}\n")
        return _REFUSED
    _configure(args, folder)
    if args.now is not None:
        time_machine.travel(args.now, tick=True).start()

    from server.settings import settings

    # Once more over what the server will really open.
    if reason := folder_refusal(folder, settings.brain_db_path):
        sys.stderr.write(f"harness: refused, {reason}\n")
        return _REFUSED
    match args.mode:
        case "prepare":
            payload = json.load(sys.stdin)
            people = [HarnessPerson(**person) for person in payload["people"]]
            asyncio.run(_prepare(people, payload["pin"]))
        case "enrol":
            people = [HarnessPerson(**person) for person in json.load(sys.stdin)["people"]]
            asyncio.run(_enrol_again(people))
        case "serve":
            _replace_senses(folder)
            if sys.platform == "win32":
                _listen_for_ctrl_c(folder)
            from server import main as server_main

            server_main.main()
        case "admin":
            return _admin(argv[split + 1 :], json.load(sys.stdin)["answers"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
