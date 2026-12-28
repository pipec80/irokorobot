"""What the harness's parent and child share (Plan 0097 D-8).

The files they talk through, the people and senses of a turn, everything the child replaces or
changes in the product, and the folders neither may touch. Nothing here imports ``server`` when
it is imported: the child reads this before its environment points inside the harness folder.

Audio contract of every WAV that travels through the harness: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
SAMPLE_RATE: Final = 16_000
DATABASE_NAME: Final = "omnibot.db"
#: The parent writes what the senses report; the child appends what the synthesizer received.
SENSES_FILE: Final = "senses.json"
SPOKEN_FILE: Final = "spoken.jsonl"
#: Windows only: the parent creates it, the child removes it and raises SIGINT.
CTRL_C_FILE: Final = "ctrl-c"
#: The child's exit code when ``iroko-admin`` did not ask for every answer it was given.
UNUSED_ANSWERS_EXIT: Final = 3

#: The product's functions the child replaces, and no others. The transcript, face detection,
#: the voice embedding and the synthesizer report what the parent says; the loading of their
#: models does nothing.
REPLACED_SENSES: Final = (
    "server.stt.transcribe",
    "server.stt.preload",
    "server.stt.is_loaded",
    "server.tts.synthesize",
    "server.tts.preload",
    "server.tts.is_loaded",
    "server.cognition.face_authentication._detect_faces_default",
    "server.vision.faces.warm_up",
    "server.cognition.speaker_authentication.embed_wav",
    "server.voice.speaker_embedding.warm_up",
)
#: Where the child points the product: its files, its model and its address.
REDIRECTED_SETTINGS: Final = (
    "BRAIN_DB_PATH",
    "DOCUMENTS_DIR",
    "LOG_DIR",
    "MODELS_DIR",
    "OLLAMA_URL",
    "SERVER_HOST",
    "SERVER_PORT",
)
#: The model names the parent may hand to the child, so what is measured is this installation's
#: models; the child takes every other setting from the product's defaults.
MODEL_SETTINGS: Final = ("OLLAMA_MODEL", "CONSOLIDATION_MODEL", "EMBEDDING_MODEL")
#: Changed only when the parent gives the child somewhere to back up (``BackupPaths``).
BACKUP_SETTINGS: Final = ("RESTIC_EXECUTABLE", "BACKUP_REPOSITORY", "BACKUP_PASSWORD_FILE")
#: The memory of a delivered robot (Plan 0097 Task 16), with face and voice.
SWITCHES_ON: Final = (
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


@dataclass(frozen=True)
class Cadence:
    """One pace of the background work that the child changes so a run can wait for it."""

    setting: str  # as the environment names it
    used: int  # seconds in the child, unless the product's cadences are asked for

    @property
    def product(self) -> int:
        """The product's default in seconds, read from ``Settings`` so it is written once.

        Importing ``server.settings`` reads the ``.env`` of the working directory into the
        process: ask from a report, never from the child.
        """
        from server.settings import Settings  # noqa: PLC0415 -- see the module docstring

        return int(Settings.model_fields[self.setting.lower()].default)


#: To be named in every report that reads a time or a background job from the harness.
COMPRESSED_CADENCES: Final = (
    Cadence("CONVERSATION_JOB_INTERVAL_S", 1),
    Cadence("DOCUMENT_QUEUE_QUIET_S", 1),
)


@dataclass(frozen=True)
class BackupPaths:
    """Where one harness server backs up: a restic, a repository and an invented password."""

    restic: str
    repository: Path
    password_file: Path


@dataclass(frozen=True)
class Senses:
    """What the replaced senses report for the next turn."""

    text: str
    faces: tuple[str, ...]  # actor ids in view; () is nobody
    voice: str | None  # the actor speaking; None is an unknown voice


@dataclass(frozen=True)
class HarnessPerson:
    """One invented person, set up by the real alta functions."""

    actor_id: str
    name: str
    role: Literal["owner", "guest"]


def folder_refusal(folder: Path, database: Path) -> str | None:
    """Say why the harness may not work there, if it may not. Nothing is opened.

    Args:
        folder: The harness folder.
        database: The database it would open.

    Returns:
        The reason, or ``None`` when both are free to use: the database is inside the folder,
        neither is the household's and no ``.env`` would be read from the folder.
    """
    root = REPO_ROOT.resolve()
    household = root / "data"
    resolved, opened = folder.resolve(), database.resolve()
    if resolved == root or resolved.is_relative_to(household) or opened.is_relative_to(household):
        return "it is the repository or its data folder"
    if not opened.is_relative_to(resolved):
        return "the database is outside the harness folder"
    if (resolved / ".env").exists():
        return "the folder holds a .env, which the server would read"
    return None


def backup_refusal(folder: Path, backup: BackupPaths) -> str | None:
    """Say why the harness may not back up there, if it may not.

    Args:
        folder: The harness folder, which holds the database.
        backup: The repository and the password file.

    Returns:
        The reason, or ``None`` when both are beside the harness folder: outside the data the
        backup takes, and inside the folder that is deleted with the scenario.
    """
    home, beside = folder.resolve(), folder.resolve().parent
    for path in (backup.repository.resolve(), backup.password_file.resolve()):
        if not path.is_relative_to(beside) or path.is_relative_to(home):
            return "the backup is not beside the harness folder"
    return None
