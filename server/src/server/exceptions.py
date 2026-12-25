"""Custom exceptions for the server package."""

from enum import StrEnum


class TranscriptionError(Exception):
    """Raised when faster-whisper cannot process the audio."""


class UnclearSpeechError(Exception):
    """Raised when Whisper's confidence in a non-empty transcript is below the threshold.

    Not a ``TranscriptionError``: the audio was processed, but the text is too doubtful to act
    on (Plan 0069 D-11). The message is fixed; the doubtful text travels only in ``text``.
    """

    def __init__(self, text: str) -> None:
        """Keep the doubtful transcript out of the message.

        Args:
            text: What Whisper heard, for the reply's ``text_heard`` only.
        """
        super().__init__("Transcript below the confidence threshold")
        self.text = text


class AudioContractError(Exception):
    """Raised when uploaded audio violates the WAV 16kHz/mono/int16 contract."""


class LLMError(Exception):
    """Raised when a local LLM operation fails."""


class TTSError(Exception):
    """Raised when Piper TTS synthesis fails."""


class BrainMemoryError(Exception):
    """Raised when the brain memory layer fails (DB, embeddings, etc)."""


class RestorePendingError(BrainMemoryError):
    """The database is not opened while a restore is half way; the message is a Spanish line."""


class ExportPlaceError(BrainMemoryError):
    """An export folder is refused (Plan 0087 D-3); the message is a closed Spanish phrase.

    It never holds the path: the operator typed it and sees it on the screen already.
    """


class UnstorableValueError(Exception):
    """Raised when a value that must never be stored is offered to the repository.

    The message is fixed and never carries the value, the subject or the predicate's content
    (ADR 0022 decision 9): a refused value leaves no trace.
    """


class SensorError(Exception):
    """Raised when sensor ingestion or processing fails."""


class VisionError(Exception):
    """Raised when the VLM backend fails to describe an image."""


class UploadTooLargeError(Exception):
    """Raised when an upload exceeds its configured per-file byte limit."""

    def __init__(self, limit: int) -> None:
        """Record the limit that was exceeded — never the oversized payload.

        Args:
            limit: The byte budget the upload exceeded.
        """
        super().__init__(f"Upload exceeds the {limit}-byte limit")
        self.limit = limit


class ImageContractError(Exception):
    """Raised when an uploaded image violates the vision image contract.

    Unlike ``VisionError`` (always a 503 — a backend failure), this is a
    422: the client sent bytes in an unknown/unsupported format, bytes
    that fail to decode as an image, or an image whose dimensions exceed
    the contract limit.
    """


class EnrollmentRejectedError(VisionError):
    """Raised when a frame fails the face-enrollment business rules.

    Attributes:
        code: Machine-readable reason — ``no_face``, ``multiple_faces``,
            ``low_quality`` or ``face_too_small``. Lets the API map to a
            422 detail and the conversational flow pick a friendly phrase.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class AmbiguousEntityError(Exception):
    """Raised when a third party's folded name and type already exist and are not re-claimed."""


class WriteRefusedError(Exception):
    """Raised when the canonical memory writer refuses a write for a closed reason.

    The message carries only the reason (for example ``not_household_member``), never the value,
    the subject or the predicate's content (ADR 0022 decisions 4 and 9).

    Attributes:
        reason: The closed, machine-readable reason.
    """

    def __init__(self, reason: str) -> None:
        """Keep everything but the closed reason out of the message.

        Args:
            reason: The closed reason the write was refused for.
        """
        super().__init__(f"memory write refused: {reason}")
        self.reason = reason


class SeedFileError(ValueError):
    """Raised when a seed file cannot be read or is not valid (Plan 0071).

    The message is the list of ``field.path: reason`` pairs, with closed reasons only: no value,
    name or phone of the file ever reaches it, its ``repr``, its cause or its context.

    Attributes:
        problems: Every ``field.path: reason`` pair found, in file order.
    """

    def __init__(self, problems: tuple[str, ...]) -> None:
        """Keep only the field paths and the closed reasons.

        Args:
            problems: The ``field.path: reason`` pairs.
        """
        super().__init__("seed file refused: " + "; ".join(problems))
        self.problems = problems


class SeedOwnerError(ValueError):
    """Raised when the database has no ready owner, or one whose name differs from the file's.

    Attributes:
        reason: ``owner_not_ready`` or ``owner_name_mismatch``; the message never holds a name.
    """

    def __init__(self, reason: str) -> None:
        """Keep only the closed reason.

        Args:
            reason: The closed reason.
        """
        super().__init__(f"seed owner refused: {reason}")
        self.reason = reason


class ReplaceRefusedError(ValueError):
    """Raised when a seed replacement is asked for after the robot learned something by voice.

    Corrections of what was said aloud are CM-6, and an old file must never resurrect what the
    owner asked to forget (ADR 0024 decision 8). The message is fixed.
    """

    def __init__(self) -> None:
        """Say only why."""
        super().__init__("the robot already learned something by voice: no replacement")


class ReplaceBlockedError(ValueError):
    """Raised when a seed replacement cannot delete an imported person another table refers to.

    A role, a face, a voice or a consent restricts the delete (a table the cleanup does not check
    on purpose: it fails loudly instead of cascading). The message is fixed.
    """

    def __init__(self) -> None:
        """Say only why."""
        super().__init__("an imported person is referred to by another table: no replacement")


class AdminPinError(ValueError):
    """Raised when the local admin's owner-PIN check fails (Plan 0073, ADR 0025 decision 4).

    There is no active owner credential, or the PIN does not match, or it is malformed. The
    message is fixed and never carries the PIN.
    """

    def __init__(self) -> None:
        """Say only that the PIN check failed."""
        super().__init__("owner PIN verification failed")


class CommissioningError(ValueError):
    """Raised when the commissioning record is in the wrong state for the call.

    The messages are fixed and never carry the interviewer's label or any household value.
    """


class CommissioningOpenError(CommissioningError):
    """Raised when a commissioning is opened while another one is still open."""

    def __init__(self) -> None:
        """Say only that one is open."""
        super().__init__("a commissioning is already open")


class CommissioningMissingError(CommissioningError):
    """Raised when the first import is applied without the interviewer's declaration."""

    def __init__(self) -> None:
        """Say only what is missing."""
        super().__init__("the first import needs the interviewer, the role and the mode")


class CommissioningClosedError(CommissioningError):
    """Raised when a commissioning is written after it was closed, or opened after one closed."""

    def __init__(self) -> None:
        """Say only that a commissioning is closed."""
        super().__init__("the commissioning is closed")


class BackupFailure(StrEnum):
    """Why a backup or a restore did not happen (Plan 0097): closed words for logs and terminal."""

    NOT_CONFIGURED = "not_configured"
    RESTIC_MISSING = "restic_missing"
    RESTIC_TOO_OLD = "restic_too_old"
    WRONG_PASSWORD = "wrong_password"  # noqa: S105 - a failure's name  # pragma: allowlist secret
    REPOSITORY_MISSING = "repository_missing"
    REPOSITORY_LOCKED = "repository_locked"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    REGISTER_CONFLICT = "register_conflict"
    UNHEALTHY = "unhealthy"
    SCHEMA_TOO_NEW = "schema_too_new"
    DATABASE_IN_USE = "database_in_use"
    RESTORE_STUCK = "restore_stuck"
    CHECK_FAILED = "check_failed"
    BUSY = "busy"


class BackupError(Exception):
    """Raised when a backup or a restore fails; the message never holds what restic printed.

    Attributes:
        reason: The closed, machine-readable reason.
    """

    def __init__(self, reason: BackupFailure) -> None:
        """Keep everything but the closed reason out of the message.

        Args:
            reason: The closed reason.
        """
        super().__init__(f"backup failed: {reason}")
        self.reason = reason
