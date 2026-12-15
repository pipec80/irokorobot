"""The gate every loaded file passes before a parser runs (Plan 0091 Task 3, ADR 0042 decisions 1-2).

A file's extension must be in a closed table (``rule_for``); then ``check_file`` proves its size
is under its format's cap and its bytes are what the extension says (magic bytes, also for every
audio and video container; for an Office file its ZIP directory and content types, read without
extracting a member but the small ``[Content_Types].xml``). Nothing here parses a file's
content: every parser runs in the child process of ``document_extract``, killed at its deadline.
Every refusal is one of the closed Spanish reasons of ``CLOSED_REASONS``; the parent shows a
child's reason only when it is one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Final, Literal
import zipfile
import zlib

from server.exceptions import BrainMemoryError

if TYPE_CHECKING:
    from pathlib import Path

    from server.memory.document_jobs import Lane

__all__ = [
    "ACTIVE",
    "CLOSED_REASONS",
    "EMPTY",
    "HEIC",
    "MAX_PDF_PAGES",
    "MEDIA_CONTAINERS",
    "NOT_FOUND",
    "NOT_UTF8",
    "NOT_WHAT_IT_SAYS",
    "NO_SOUND",
    "NO_SPEECH",
    "NO_TEXT",
    "NO_TEXT_IN_IMAGE",
    "OFFICE_NOT_SAFE",
    "OLD_OR_MACRO_OFFICE",
    "TOO_LONG_RECORDING",
    "TOO_MANY_PAGES",
    "TOO_MANY_PIXELS",
    "TOO_MANY_ROWS",
    "TOO_SLOW",
    "UNKNOWN_FORMAT",
    "UNREADABLE",
    "DocumentFileFormat",
    "DocumentRefusedError",
    "FormatRule",
    "Progress",
    "check_file",
    "lane_of",
    "rule_for",
    "too_big",
]

#: Reports a long reading: ``(done, total)`` pages, or minutes of a recording.
type Progress = Callable[[int, int], None]
#: The stored format of a loaded file (``document_store.DocumentFormat`` without ``camera``).
type DocumentFileFormat = Literal[
    "md", "txt", "pdf", "docx", "xlsx", "csv", "image", "audio", "video"
]

_MB: Final = 1_000_000

UNKNOWN_FORMAT: Final = "Ese formato todavía no lo leo."
HEIC: Final = "Esa foto está en HEIC; guárdala como JPG y vuelve a intentarlo."
OLD_OR_MACRO_OFFICE: Final = (
    "Ese archivo es de un Office antiguo o con macros; guárdalo como .docx o .xlsx y vuelve a "
    "intentarlo."
)
NOT_WHAT_IT_SAYS: Final = "Ese archivo no es lo que dice su extensión; no lo abro."
OFFICE_NOT_SAFE: Final = (
    "Ese archivo de Office trae partes demasiado grandes o fuera de lugar; no lo abro."
)
UNREADABLE: Final = "No pude leer ese archivo."
NOT_FOUND: Final = "No encuentro ese archivo; revisa la ruta."
EMPTY: Final = "Ese archivo está vacío."
TOO_SLOW: Final = "Ese archivo tardó demasiado en leerse; no lo guardo."
NOT_UTF8: Final = "Ese archivo no está en UTF-8; guárdalo como UTF-8 y vuelve a intentarlo."
NO_TEXT: Final = "Este PDF no tiene texto que pueda leer."
TOO_MANY_PAGES: Final = "Ese PDF pasa de 1.000 páginas; no lo leo."
ACTIVE: Final = "Este PDF trae enlaces, firmas, adjuntos o acciones; no lo abro."
TOO_MANY_ROWS: Final = "Esa hoja pasa de 20.000 filas; no la leo."
NO_TEXT_IN_IMAGE: Final = "No encontré texto en esa foto."
TOO_MANY_PIXELS: Final = "Esa foto pasa de 40 megapíxeles; no la leo."
NO_SOUND: Final = "Ese archivo no tiene sonido que pueda transcribir."
TOO_LONG_RECORDING: Final = "Esa grabación pasa de 60 minutos; no la leo."
NO_SPEECH: Final = "No escuché palabras en esa grabación."


def too_big(max_bytes: int) -> str:
    """The closed reason for a file over *max_bytes* (one of the table's caps)."""
    return f"Ese archivo pasa de {max_bytes // _MB} MB; no lo leo."


class DocumentRefusedError(BrainMemoryError):
    """A document the robot does not store, with the closed Spanish reason to show the owner."""

    def __init__(self, reason: str) -> None:
        """Keep the reason.

        Args:
            reason: One of this module's closed Spanish reasons.
        """
        super().__init__(reason)
        self.reason = reason


type _Check = Literal["text", "csv", "pdf", "jpeg", "png", "docx", "xlsx", "media"]


@dataclass(frozen=True)
class FormatRule:
    """One row of ADR 0042's table: what a file of one extension is stored as and capped at.

    Attributes:
        stored: The stored format.
        max_bytes: The largest file read.
        child: Parsed in the child process.
        check: Which bytes prove the file is what its extension says.
        per_unit: Followed with a deadline per page or minute it reports (a PDF or a recording)
            instead of a total time limit.
        max_units: The most pages or minutes (the cap that bounds a ``per_unit`` reading): the
            parent kills a child that reports a total above it.
    """

    stored: DocumentFileFormat
    max_bytes: int
    child: bool
    check: _Check
    per_unit: bool = False
    max_units: int = 0


#: The most pages any PDF may have, typed or scanned.
MAX_PDF_PAGES: Final = 1000
#: The longest recording read, in minutes.
MAX_RECORDING_MINUTES: Final = 60
_TEXT_BYTES: Final = 10 * _MB
_PDF: Final = FormatRule("pdf", 300 * _MB, True, "pdf", per_unit=True, max_units=MAX_PDF_PAGES)
_AUDIO: Final = FormatRule(
    "audio", 500 * _MB, True, "media", per_unit=True, max_units=MAX_RECORDING_MINUTES
)
_VIDEO: Final = FormatRule(
    "video", 500 * _MB, True, "media", per_unit=True, max_units=MAX_RECORDING_MINUTES
)
_JPEG: Final = FormatRule("image", 20 * _MB, True, "jpeg")
_RULES: Final[Mapping[str, FormatRule]] = {
    ".md": FormatRule("md", _TEXT_BYTES, False, "text"),
    ".txt": FormatRule("txt", _TEXT_BYTES, False, "text"),
    ".csv": FormatRule("csv", _TEXT_BYTES, True, "csv"),
    ".docx": FormatRule("docx", _TEXT_BYTES, True, "docx"),
    ".xlsx": FormatRule("xlsx", _TEXT_BYTES, True, "xlsx"),
    ".pdf": _PDF,
    ".jpg": _JPEG,
    ".jpeg": _JPEG,
    ".png": FormatRule("image", 20 * _MB, True, "png"),
    **dict.fromkeys((".mp3", ".m4a", ".ogg", ".opus", ".wav"), _AUDIO),
    ".mp4": _VIDEO,
    ".mov": _VIDEO,
}
#: The stored formats whose reading needs the heavy models (a transcription).
_HEAVY_FORMATS: Final[frozenset[DocumentFileFormat]] = frozenset({"audio", "video"})
_OWN_REASON: Final[Mapping[str, str]] = {
    ".heic": HEIC,
    **dict.fromkeys((".doc", ".xls", ".docm", ".xlsm"), OLD_OR_MACRO_OFFICE),
}

#: Every reason a refusal may show; a child's refusal outside it is shown as ``UNREADABLE``.
CLOSED_REASONS: Final = frozenset(
    {
        UNKNOWN_FORMAT,
        HEIC,
        OLD_OR_MACRO_OFFICE,
        NOT_WHAT_IT_SAYS,
        OFFICE_NOT_SAFE,
        UNREADABLE,
        NOT_FOUND,
        EMPTY,
        TOO_SLOW,
        NOT_UTF8,
        NO_TEXT,
        TOO_MANY_PAGES,
        ACTIVE,
        TOO_MANY_ROWS,
        NO_TEXT_IN_IMAGE,
        TOO_MANY_PIXELS,
        NO_SOUND,
        TOO_LONG_RECORDING,
        NO_SPEECH,
        *(too_big(rule.max_bytes) for rule in _RULES.values()),
    }
)

#: Each media extension's container, named as PyAV's demuxer for it: the gate checks the bytes of
#: that container and the child opens the file with that demuxer alone (ADR 0043 decision 3).
MEDIA_CONTAINERS: Final[Mapping[str, str]] = {
    ".mp3": "mp3",
    ".ogg": "ogg",
    ".opus": "ogg",
    ".wav": "wav",
    ".m4a": "mov",
    ".mp4": "mov",
    ".mov": "mov",
}

_MAGIC_WINDOW: Final = 1024
_CSV_WINDOW: Final = 65_536
_PDF_MAGIC: Final = b"%PDF-"
_ZIP_MAGIC: Final = b"PK\x03\x04"
_ID3_MAGIC: Final = b"ID3"
_OGG_MAGIC: Final = b"OggS"
_RIFF_MAGIC: Final = b"RIFF"
_WAVE_MAGIC: Final = b"WAVE"
_FTYP_BOX: Final = b"ftyp"
# An MPEG audio frame starts with eleven set bits; a reserved version (01) or no layer (00, which
# is AAC's ADTS) is not MPEG audio.
_MPEG_SYNC: Final = 0xFF
_MPEG_SYNC_BITS: Final = 0xE0
_MPEG_VERSION_BITS: Final = 0x18
_MPEG_RESERVED_VERSION: Final = 0x08
_MPEG_LAYER_BITS: Final = 0x06
_MAGIC: Final[Mapping[_Check, bytes]] = {
    "jpeg": b"\xff\xd8\xff",
    "png": b"\x89PNG\r\n\x1a\n",
    "docx": _ZIP_MAGIC,
    "xlsx": _ZIP_MAGIC,
}
# An Office file's ZIP: what it may hold before a member is decompressed.
_MAX_UNPACKED: Final = 100 * _MB
_MAX_RATIO: Final = 100
# A small part may compress far past the ratio (a run of empty cells); it cannot bomb, since the
# total is capped, so the ratio is checked on parts larger than this only.
_RATIO_FROM: Final = _MB
_MAX_MEMBERS: Final = 10_000
_MAX_CONTENT_TYPES: Final = _MB
_CONTENT_TYPES: Final = "[Content_Types].xml"
_MAIN_PART: Final[Mapping[_Check, bytes]] = {
    "docx": b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "xlsx": b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
}
_MACRO_PARTS: Final = ("vbaproject", "vbadata", "vbaprojectsignature")
_DRIVE: Final = re.compile(r"^[A-Za-z]:")


def rule_for(path: Path) -> FormatRule:
    """The rule of *path*'s extension (case does not matter).

    Raises:
        DocumentRefusedError: ``HEIC`` for a HEIC photo, ``OLD_OR_MACRO_OFFICE`` for a ``.doc``,
            ``.xls``, ``.docm`` or ``.xlsm``, else ``UNKNOWN_FORMAT`` outside the table.
    """
    suffix = path.suffix.lower()
    rule = _RULES.get(suffix)
    if rule is None:
        raise DocumentRefusedError(_OWN_REASON.get(suffix, UNKNOWN_FORMAT))
    return rule


def lane_of(rule: FormatRule) -> Lane:
    """The lane that reads a file of *rule*: the heavy one for audio and video, else the light one.

    Decided from the rule alone: the parent never parses a file. A PDF is light here; one that
    turns out to need OCR is moved to the heavy lane by the worker, when the child reports it.

    Args:
        rule: The file's rule (``rule_for``).

    Returns:
        ``Lane.HEAVY`` for a recording, ``Lane.LIGHT`` for every other format.
    """
    # The queue's own module imports this one for the closed reasons, so the enum is read here.
    from server.memory.document_jobs import Lane  # noqa: PLC0415 - import cycle with document_jobs

    return Lane.HEAVY if rule.stored in _HEAVY_FORMATS else Lane.LIGHT


def _head(path: Path, size: int) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(size)
    except OSError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc


def _is_mpeg_frame(head: bytes) -> bool:
    """Whether *head* opens with an MPEG audio frame header (sync bits, real version and layer)."""
    if len(head) < 2 or head[0] != _MPEG_SYNC:  # noqa: PLR2004 - two bytes of header
        return False
    second = head[1]
    return (
        second & _MPEG_SYNC_BITS == _MPEG_SYNC_BITS
        and second & _MPEG_VERSION_BITS != _MPEG_RESERVED_VERSION
        and second & _MPEG_LAYER_BITS != 0
    )


def _media_magic(head: bytes, container: str | None) -> bool:
    """Whether *head* is how a file of *container* (``MEDIA_CONTAINERS``) begins.

    ``ID3`` or an MPEG frame for ``mp3``; ``OggS`` for ``ogg``; ``RIFF`` … ``WAVE`` for ``wav``;
    an ``ftyp`` box at offset 4 for ``mov`` (the ISO family: ``.m4a``, ``.mp4``, ``.mov``).
    """
    match container:
        case "mp3":
            return head.startswith(_ID3_MAGIC) or _is_mpeg_frame(head)
        case "ogg":
            return head.startswith(_OGG_MAGIC)
        case "wav":
            return head.startswith(_RIFF_MAGIC) and head[8:12] == _WAVE_MAGIC
        case "mov":
            return head[4:8] == _FTYP_BOX
        case _:
            return False


def _leaves_the_archive(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return name.startswith(("/", "\\")) or bool(_DRIVE.match(name)) or ".." in parts


def _check_members(members: list[zipfile.ZipInfo]) -> None:
    if len(members) > _MAX_MEMBERS or sum(m.file_size for m in members) > _MAX_UNPACKED:
        raise DocumentRefusedError(OFFICE_NOT_SAFE)
    for member in members:
        if _leaves_the_archive(member.filename):
            raise DocumentRefusedError(OFFICE_NOT_SAFE)
        if member.file_size > _RATIO_FROM and (
            member.file_size > _MAX_RATIO * max(member.compress_size, 1)
        ):
            raise DocumentRefusedError(OFFICE_NOT_SAFE)
        if any(part in member.filename.lower() for part in _MACRO_PARTS):
            raise DocumentRefusedError(OLD_OR_MACRO_OFFICE)


def _check_office(path: Path, check: _Check) -> None:
    """The ZIP's directory and content types, without extracting any other member."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            _check_members(members)
            # By name, as the parsers look it up: with a duplicated name both read the last.
            try:
                types = archive.getinfo(_CONTENT_TYPES)
            except KeyError as exc:
                raise DocumentRefusedError(NOT_WHAT_IT_SAYS) from exc
            if types.file_size > _MAX_CONTENT_TYPES:
                raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
            declared = archive.read(types)
    # An encrypted member (RuntimeError) or a broken deflate stream (zlib.error) is a damaged
    # file, never a traceback.
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        EOFError,
        RuntimeError,
        zlib.error,
    ) as exc:
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS) from exc
    except ValueError as exc:
        # A member name that claims UTF-8 and is not (``UnicodeDecodeError``): a crafted archive.
        raise DocumentRefusedError(OFFICE_NOT_SAFE) from exc
    except OSError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if b"macroenabled" in declared.lower():
        raise DocumentRefusedError(OLD_OR_MACRO_OFFICE)
    if _MAIN_PART[check] not in declared:
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS)


def _check_magic(path: Path, check: _Check) -> None:
    """An image or an Office file begins with its magic bytes; an Office file is also opened."""
    if not _head(path, _MAGIC_WINDOW).startswith(_MAGIC[check]):
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
    if check in _MAIN_PART:
        _check_office(path, check)


def check_file(path: Path, rule: FormatRule) -> None:
    """Refuse *path* unless it is under its cap and its bytes are what its extension says.

    The size is read first, so a file over its cap is never opened. A recording must begin as its
    container does (``_media_magic``), so a playlist or a concat script named as audio never
    reaches FFmpeg; a text is left to its own reader.

    Args:
        path: The file the owner chose.
        rule: Its rule (``rule_for``).

    Raises:
        DocumentRefusedError: ``NOT_FOUND``, ``UNREADABLE``, ``too_big``, ``EMPTY``,
            ``NOT_WHAT_IT_SAYS``, ``OFFICE_NOT_SAFE`` or ``OLD_OR_MACRO_OFFICE``.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError as exc:
        raise DocumentRefusedError(NOT_FOUND) from exc
    except OSError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if size > rule.max_bytes:
        raise DocumentRefusedError(too_big(rule.max_bytes))
    if size == 0:
        raise DocumentRefusedError(EMPTY)
    match rule.check:
        case "text":
            return
        case "media":
            container = MEDIA_CONTAINERS.get(path.suffix.lower())
            if not _media_magic(_head(path, _MAGIC_WINDOW), container):
                raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
        case "csv":
            if b"\x00" in _head(path, _CSV_WINDOW):
                raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
        case "pdf":
            if _PDF_MAGIC not in _head(path, _MAGIC_WINDOW):
                raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
        case _:
            _check_magic(path, rule.check)
