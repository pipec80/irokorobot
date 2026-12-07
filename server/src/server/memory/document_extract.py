"""A document's text, one adapter per format (Plan 0088 D-9, Plan 0091, ADR 0034 and ADR 0042).

``EXTRACTORS`` is a closed table from a file extension to its extractor. Every file passes the
gate first (``document_gate``: its extension, its cap, its bytes). Markdown and text are then
read as UTF-8 (a BOM is accepted) here; every other format is parsed in a child process
(``python -I -m server.memory.document_extract --format <stored> --token <token> FILE``) killed
at its deadline, so a file built to hang, crash or bloat a parser stores nothing and never
touches the server's process. A text, Office, CSV or image file has a total time limit; a PDF
(read page by page, a page from its text layer or else by the OCR) and a recording have a
deadline per page or minute instead, bounded as a whole by their page or minute cap (ADR 0043
decision 4). A PDF's or a photograph's child also limits its own memory before it parses
anything (a Windows Job Object; ``settings.document_child_memory_mb``): a page too heavy for it
ends the child and the file is refused as ``TOO_HEAVY``, the server never touched. The cap is
Windows-only until a Linux host is measured (Pipec, Plan 0092 fix round 1): there the per-unit
deadline and the pixel caps remain. Every refusal carries a closed Spanish reason for the person
at the terminal; nothing here logs a text.

The child's protocol: the pages as JSON on stdout, a list of exactly ``{"text": <str>,
"confidence": <null or a number from 0 to 1>}`` objects (the confidence is the lowest OCR line
score of the page, null where no OCR read it); anything else is refused as unreadable. On stderr, ``<token> progress <done>
<total>`` lines as it goes (pages, or minutes of a recording) and, on a refusal, ``<token>
refused <reason>`` and the exit code ``_EXIT_REFUSED``. The token is random for each run, so a
line a parser library prints (which may carry a file's words) can never pass for the protocol
and buy the child more time; any other stderr line is ignored.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import functools
import json
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import time
from typing import IO, Final
import unicodedata

from server.memory.document_gate import (
    ACTIVE,
    CLOSED_REASONS,
    EMPTY,
    NO_TEXT,
    NOT_UTF8,
    NOT_WHAT_IT_SAYS,
    TOO_MANY_PAGES,
    TOO_SLOW,
    UNKNOWN_FORMAT,
    UNREADABLE,
    DocumentFileFormat,
    DocumentRefusedError,
    FormatRule,
    Progress,
    check_file,
    rule_for,
)

__all__ = [
    "EXTRACTORS",
    "EXTRACT_TIMEOUT_S",
    "MAX_FILE_BYTES",
    "TOO_HEAVY",
    "DocumentFileFormat",
    "DocumentRefusedError",
    "ExtractedText",
    "Extractor",
    "ReadPage",
    "extract_text",
    "progress_printer",
]

#: The largest Markdown or text file read.
MAX_FILE_BYTES: Final = 10_000_000
#: Seconds a text, Office, CSV or image child may run in all (a PDF and a recording have a
#: deadline per unit, ``settings.document_unit_stall_s``). Not ``Final``: a test shortens it.
EXTRACT_TIMEOUT_S: float = 30.0
# pypdf's limit on one decompressed stream, set in the child below its own default (75 MB). The
# memory the child takes is bounded by this and the time limit only (Plan 0088 D-9, accepted).
_MAX_DECOMPRESSED_BYTES: Final = 20_000_000
# A text file holds no NUL byte; a few stray control characters are cleaned, more is binary.
_MAX_CONTROL_SHARE: Final = 0.01
_MAX_STRAY_CONTROLS: Final = 8
_KEPT_CONTROLS: Final = frozenset("\n\t")

_EXIT_REFUSED: Final = 6
_PROGRESS: Final = "progress"
_REFUSED: Final = "refused"
# The two keys of each page the child writes on stdout, and no other.
_TEXT_KEY: Final = "text"
_CONFIDENCE_KEY: Final = "confidence"
# The child's output read at most: far above a 1,000-page text, far below the laptop's memory.
_MAX_CHILD_OUTPUT: Final = 64_000_000
_MAX_LINE: Final = 4096
_TOKEN_BYTES: Final = 16
# A long reading counts minutes for a recording and pages for the rest.
_MINUTES: Final = frozenset({"audio", "video"})
_READ_CHUNK: Final = 65_536

#: The closed reason for a page the child could not read inside its memory cap (Plan 0092 Task 15).
#: It lives here, not in ``document_gate``, because only this module's child can produce it.
TOO_HEAVY: Final = "Ese archivo tiene una página demasiado pesada para leerla; no lo guardo."
# What the parent shows from a child's ``refused`` line: the gate's reasons and this one.
_CHILD_REASONS: Final = CLOSED_REASONS | {TOO_HEAVY}
# Only the children that render or decode a page and read it by the OCR are capped: their peak was
# measured (A4 scan: 709 MB, 40 MP page or photograph: 966 MB). A recording's Whisper model is far
# larger and the Office and CSV formats are not measured.
_CAPPED_FORMATS: Final = frozenset({"pdf", "image"})
_MEMORY_FLAG: Final = "--memory-mb"
_MEGABYTE: Final = 1024 * 1024
# An allocation fails only when the commit is within one allocation of the cap, so a child that
# fails with a peak past this share of its cap failed of memory, whatever exception it raised
# (numpy's MemoryError, ONNX Runtime's «bad allocation», PDFium's refusal to make a bitmap).
_MEMORY_SHARE: Final = 0.75


#: One page as the child reads it: its text and the lowest OCR line score (0 to 1), or ``None``
#: when no OCR read it (a text layer, Markdown, text, Office, CSV, a recording).
type ReadPage = tuple[str, float | None]


@dataclass(frozen=True)
class ExtractedText:
    """The text of one file: one entry per page (a single one for Markdown and text).

    Attributes:
        format: The stored format.
        pages: The text of each page.
        confidences: One per page, the lowest OCR line score of that page (0 to 1), or ``None``
            where no OCR read it. Left out, every page has none.
    """

    format: DocumentFileFormat
    pages: tuple[str, ...] = field(repr=False)
    confidences: tuple[float | None, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        """Give every page no confidence when none were given; refuse a count that differs."""
        if not self.confidences:
            object.__setattr__(self, "confidences", (None,) * len(self.pages))
        elif len(self.confidences) != len(self.pages):
            raise ValueError("one confidence per page")


type Extractor = Callable[[Path, FormatRule, Progress | None], ExtractedText]


def clean_text(text: str) -> str:
    """*text* without control characters (but line breaks and tabs) or invisible format ones.

    A right-to-left override, a zero-width space or a terminal escape never reaches a section,
    the screen of `iroko-admin` or a spoken answer.
    """
    return "".join(
        character
        for character in text.replace("\r\n", "\n").replace("\r", "\n")
        if character in _KEPT_CONTROLS or unicodedata.category(character)[0] != "C"
    )


def _looks_binary(raw: bytes, text: str) -> bool:
    """A NUL byte, or more control characters than a text file has."""
    if b"\x00" in raw:
        return True
    controls = sum(1 for c in text if c not in _KEPT_CONTROLS and unicodedata.category(c) == "Cc")
    return controls > max(_MAX_STRAY_CONTROLS, len(text) * _MAX_CONTROL_SHARE)


def _read_utf8(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        if b"\x00" in raw:
            raise DocumentRefusedError(NOT_WHAT_IT_SAYS) from exc
        raise DocumentRefusedError(NOT_UTF8) from exc
    if _looks_binary(raw, text):
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
    cleaned = clean_text(text).strip()
    if not cleaned:
        raise DocumentRefusedError(EMPTY)
    return cleaned


def _utf8_text(path: Path, rule: FormatRule, _progress: Progress | None) -> ExtractedText:
    return ExtractedText(format=rule.stored, pages=(_read_utf8(path),))


def _child_command(path: Path, stored: str, token: str) -> Sequence[str]:
    """The child that parses a file: this interpreter, isolated, running this module.

    On Windows a PDF's or a photograph's child is also told its memory cap in MB
    (``settings.document_child_memory_mb``); no other child, and no child on another system.
    """
    from server.settings import settings  # noqa: PLC0415 - the child never needs the settings

    capped = sys.platform == "win32" and stored in _CAPPED_FORMATS
    cap = [_MEMORY_FLAG, str(settings.document_child_memory_mb)] if capped else []
    return [
        sys.executable,
        "-I",
        "-m",
        "server.memory.document_extract",
        "--format",
        stored,
        "--token",
        token,
        *cap,
        str(path),
    ]


def _drain(stream: IO[bytes], into: bytearray) -> None:
    """Read *stream* to its end into *into*, keeping at most ``_MAX_CHILD_OUTPUT`` bytes."""
    while chunk := stream.read(_READ_CHUNK):
        if len(into) <= _MAX_CHILD_OUTPUT:
            into.extend(chunk)


def _lines(stream: IO[bytes], into: queue.Queue[str | None]) -> None:
    """Put each stderr line of the child on *into*, then ``None`` at its end."""
    for raw in iter(lambda: stream.readline(_MAX_LINE), b""):
        into.put(raw.decode("utf-8", errors="replace").strip())
    into.put(None)


def _parse_progress(line: str) -> tuple[int, int] | None:
    match line.split():
        case [word, done, total] if word == _PROGRESS and done.isdigit() and total.isdigit():
            return int(done), int(total)
        case _:
            return None


@dataclass
class _ChildRun:
    """What the parent learnt from the child's stderr while it ran."""

    done: int = -1
    total: int | None = None
    refusal: str | None = None


def _window_s(rule: FormatRule) -> float:
    """Seconds the child of *rule* gets: for each unit it reports, or in all (no unit)."""
    from server.settings import settings  # noqa: PLC0415 - the child never needs the settings

    return settings.document_unit_stall_s if rule.per_unit else EXTRACT_TIMEOUT_S


def _credible(rule: FormatRule, run: _ChildRun, done: int, total: int) -> bool:
    """Whether a child's report can be true: the parent does not trust it.

    ``done`` is within ``total``, ``total`` is within the rule's cap and, once reported, never
    changes. Since ``done`` must also rise to renew a window, a child gets at most ``max_units + 1``
    windows: the page or minute cap bounds the whole reading whatever the child says.
    """
    return done <= total <= rule.max_units and run.total in (None, total)


def _follow(
    child: subprocess.Popen[bytes], rule: FormatRule, token: str, progress: Progress | None
) -> _ChildRun:
    """Follow the child's stderr until it ends; kill it at its deadline.

    A child of a rule with ``per_unit`` must report its first unit, and each next one, within
    the window: a report that goes further than the last one gives it a new window, silence past
    it is ``TOO_SLOW``, and so is a report that is not credible (``_credible``). Any other child
    has one window in all. Only a line that starts with the run's *token* is read as the protocol.

    Raises:
        DocumentRefusedError: ``TOO_SLOW`` at the deadline or for a report that cannot be true.
    """
    assert child.stderr is not None  # noqa: S101 - Popen was given stderr=PIPE
    events: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_lines, args=(child.stderr, events), daemon=True).start()
    run = _ChildRun()
    window_s = _window_s(rule)
    deadline = time.monotonic() + window_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DocumentRefusedError(TOO_SLOW)
        try:
            line = events.get(timeout=remaining)
        except queue.Empty:
            continue
        if line is None:
            break
        if not line.startswith(f"{token} "):
            continue
        line = line.removeprefix(f"{token} ")
        if (reported := _parse_progress(line)) is not None:
            done, total = reported
            if rule.per_unit:
                if not _credible(rule, run, done, total):
                    raise DocumentRefusedError(TOO_SLOW)
                # A repeated report is not a unit done: it buys no time.
                if done > run.done:
                    deadline = time.monotonic() + window_s
            run.done = max(run.done, done)
            run.total = total
            if progress is not None:
                progress(*reported)
        elif line.startswith(f"{_REFUSED} "):
            reason = line.removeprefix(f"{_REFUSED} ")
            run.refusal = reason if reason in _CHILD_REASONS else UNREADABLE
    try:
        child.wait(timeout=max(deadline - time.monotonic(), 0.01))
    except subprocess.TimeoutExpired as exc:
        raise DocumentRefusedError(TOO_SLOW) from exc
    return run


def _read_page(entry: object) -> ReadPage | None:
    """*entry* as a page when it is exactly ``{"text": <str>, "confidence": <null or 0..1>}``."""
    if not isinstance(entry, dict) or entry.keys() != {_TEXT_KEY, _CONFIDENCE_KEY}:
        return None
    text, confidence = entry[_TEXT_KEY], entry[_CONFIDENCE_KEY]
    if not isinstance(text, str):
        return None
    if confidence is None:
        return text, None
    is_number = isinstance(confidence, int | float) and not isinstance(confidence, bool)
    if is_number and 0 <= confidence <= 1:  # false for a NaN and an infinity
        return text, float(confidence)
    return None


def _pages_of(output: bytes) -> list[ReadPage]:
    """The child's pages from its JSON: a list of exactly ``{"text", "confidence"}`` objects.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` for anything else; the child is never trusted.
    """
    try:
        entries = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not isinstance(entries, list):
        raise DocumentRefusedError(UNREADABLE)
    pages: list[ReadPage] = []
    for entry in entries:
        page = _read_page(entry)
        if page is None:
            raise DocumentRefusedError(UNREADABLE)
        pages.append(page)
    return pages


def _in_child(path: Path, rule: FormatRule, progress: Progress | None) -> ExtractedText:
    """Parse *path* in the child; the parent reads only its JSON and its closed lines."""
    output = bytearray()
    token = secrets.token_hex(_TOKEN_BYTES)
    with subprocess.Popen(  # noqa: S603 - a fixed command; the path is an argument, never a shell
        _child_command(path, rule.stored, token), stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        assert child.stdout is not None  # noqa: S101 - Popen was given stdout=PIPE
        reader = threading.Thread(target=_drain, args=(child.stdout, output), daemon=True)
        reader.start()
        try:
            run = _follow(child, rule, token, progress)
        finally:
            if child.poll() is None:
                child.kill()
        reader.join()
    if child.returncode == _EXIT_REFUSED and run.refusal is not None:
        raise DocumentRefusedError(run.refusal)
    if child.returncode != 0 or len(output) > _MAX_CHILD_OUTPUT:
        raise DocumentRefusedError(UNREADABLE)
    pages = _pages_of(bytes(output))
    return ExtractedText(
        format=rule.stored,
        pages=tuple(clean_text(text).strip() for text, _confidence in pages),
        confidences=tuple(confidence for _text, confidence in pages),
    )


#: The closed table of formats: a lower-case extension to its extractor.
EXTRACTORS: Final[Mapping[str, Extractor]] = {
    ".md": _utf8_text,
    ".txt": _utf8_text,
    **dict.fromkeys(
        (
            ".csv",
            ".docx",
            ".xlsx",
            ".pdf",
            ".jpg",
            ".jpeg",
            ".png",
            ".mp3",
            ".m4a",
            ".ogg",
            ".opus",
            ".wav",
            ".mp4",
            ".mov",
        ),
        _in_child,
    ),
}


def progress_printer(path: Path, write_text: Callable[[str], None]) -> Progress:
    """A ``Progress`` that prints «Leyendo… página 3 de 750» (or «minuto») as a reading goes.

    Args:
        path: The file being read; a recording counts minutes, every other format pages.
        write_text: Prints one line (the terminal of `iroko-admin` or of the alta).
    """
    try:
        unit = "minuto" if rule_for(path).stored in _MINUTES else "página"
    except DocumentRefusedError:
        unit = "página"  # the extraction refuses it with its own reason right after

    def show(done: int, total: int) -> None:
        if done > 0:
            write_text(f"Leyendo… {unit} {done} de {total}")

    return show


def extract_text(path: Path, *, progress: Progress | None = None) -> ExtractedText:
    """Read one file's text by its extension, after the gate.

    Args:
        path: A file the owner chose.
        progress: Told ``(done, total)`` as a long reading goes (pages, or minutes).

    Returns:
        Its text, page by page.

    Raises:
        DocumentRefusedError: With its closed reason (``document_gate.CLOSED_REASONS``): a format
            outside the table, a file over its cap or not what its extension says, a text not in
            UTF-8 or empty, a parser's refusal, a crash, or a child slower than its limit.
    """
    rule = rule_for(path)
    check_file(path, rule)
    extractor = EXTRACTORS.get(path.suffix.lower())
    if extractor is None:
        raise DocumentRefusedError(UNKNOWN_FORMAT)
    return extractor(path, rule, progress)


# --- the child ------------------------------------------------------------------------------------


# The run's token, given by the parent on the command line (``_child``).
_token = ""


def _tell_parent(line: str) -> None:
    """Write one protocol line, with the run's token, to stderr in UTF-8 whatever the console."""
    sys.stderr.buffer.write(f"{_token} {line}\n".encode())
    sys.stderr.buffer.flush()


def _report(done: int, total: int) -> None:
    """Tell the parent how far a long reading is."""
    _tell_parent(f"{_PROGRESS} {done} {total}")


def _plain(texts: Sequence[str]) -> list[ReadPage]:
    """Pages no OCR read: their text, and no confidence."""
    return [(text, None) for text in texts]


def _pdf_pages(path: Path, progress: Progress) -> Sequence[ReadPage]:
    """A PDF's pages, each from its text layer or else read by the OCR (ADR 0043 decision 1).

    A text-layer page has no confidence; a page the OCR read has its lowest line score.

    The checks run in this order: encrypted; more than 1,000 pages; active content, always. Then
    each page keeps its text when it has any; a page with none is rendered and read by the OCR.
    No code in an image is ever looked for, decoded or followed, and none refuses the PDF.
    Progress is told as soon as the pages are counted and after every page, so the parent follows
    its deadline per page.
    """
    from pypdf import PdfReader, overwrite_configuration  # noqa: PLC0415 - only the child parses

    overwrite_configuration(
        zlib_maximum_output_length=_MAX_DECOMPRESSED_BYTES,
        maximum_declared_stream_length=_MAX_DECOMPRESSED_BYTES,
    )
    from server.memory.document_scanned import (  # noqa: PLC0415 - loads numpy
        MAX_SCANNED_PAGES,
        ScannedPages,
    )
    from server.memory.pdf_inspect import holds_active_content  # noqa: PLC0415

    reader = PdfReader(path)
    if reader.is_encrypted:
        raise DocumentRefusedError(NO_TEXT)
    total = len(reader.pages)
    if total > MAX_SCANNED_PAGES:
        raise DocumentRefusedError(TOO_MANY_PAGES)
    progress(0, total)
    if holds_active_content(reader):
        raise DocumentRefusedError(ACTIVE)
    pages: list[ReadPage] = []
    with ScannedPages(path) as scanned:
        for index, page in enumerate(reader.pages):
            layer = (page.extract_text() or "").strip()
            pages.append((layer, None) if layer else scanned.read(index))
            progress(index + 1, total)
    if not any(text for text, _confidence in pages):
        raise DocumentRefusedError(NO_TEXT)
    return pages


def _office_pages(path: Path, _progress: Progress) -> Sequence[ReadPage]:
    from server.memory import document_office  # noqa: PLC0415 - only the child parses

    match path.suffix.lower():
        case ".docx":
            return _plain(document_office.docx_pages(path))
        case ".xlsx":
            return _plain(document_office.xlsx_pages(path))
        case _:
            return _plain(document_office.csv_pages(path))


def _image_pages(path: Path, _progress: Progress) -> Sequence[ReadPage]:
    from server.memory.document_image import image_pages  # noqa: PLC0415 - loads the OCR

    return image_pages(path)


def _media_pages(path: Path, progress: Progress) -> Sequence[ReadPage]:
    from server.memory.document_media import media_pages  # noqa: PLC0415 - loads Whisper

    return _plain(media_pages(path, progress=progress))


type _ChildReader = Callable[[Path, Progress], Sequence[ReadPage]]

#: What the child runs for each stored format.
_CHILD_READERS: Final[Mapping[str, _ChildReader]] = {
    "pdf": _pdf_pages,
    "docx": _office_pages,
    "xlsx": _office_pages,
    "csv": _office_pages,
    "image": _image_pages,
    "audio": _media_pages,
    "video": _media_pages,
}


# The child limits itself, before it parses anything: no moment exists when it runs unlimited,
# and the venv's launcher process (which starts the real interpreter) is no race for a parent that
# would have to put the child in a job after it started.
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _JOB_EXTENDED_LIMITS: Final = 9  # JobObjectExtendedLimitInformation
    _JOB_LIMIT_PROCESS_MEMORY: Final = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY

    class _JobBasicLimits(ctypes.Structure):
        _fields_ = (
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        )

    class _JobExtendedLimits(ctypes.Structure):
        _fields_ = (
            ("BasicLimitInformation", _JobBasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        )

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = (
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        )

    def _limit_memory(limit_bytes: int) -> None:
        """Put this process in a Job Object that fails any allocation past *limit_bytes* of commit.

        Raises:
            OSError: If Windows refuses the job; the child then ends and the file is unreadable.
        """
        _peak_reader()  # bound now, while this process still has room (see its docstring)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        )
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        limits = _JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_LIMIT_PROCESS_MEMORY
        limits.ProcessMemoryLimit = limit_bytes
        job = kernel32.CreateJobObjectW(None, None)  # kept open: the job lives as long as the child
        if (
            not job
            or not kernel32.SetInformationJobObject(
                job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
            or not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    @functools.cache
    def _peak_reader() -> Callable[[], int]:
        """Bind ``GetProcessMemoryInfo`` for this process, once; the reader it returns allocates nothing.

        ``_limit_memory`` calls it before the cap exists, so that telling a memory death later
        never loads a library or builds a structure inside a process that has no room left.
        """
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi")
        psapi.GetProcessMemoryInfo.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(_ProcessMemoryCounters),
            wintypes.DWORD,
        )
        process = kernel32.GetCurrentProcess()
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)

        def peak() -> int:
            if not psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                return 0
            return int(counters.PeakPagefileUsage)

        return peak

    def _peak_memory() -> int:
        """The most memory this process has had committed, in bytes (0 when Windows will not say)."""
        return _peak_reader()()

else:

    def _limit_memory(_limit_bytes: int) -> None:
        """Not available: the cap is Windows-only, and the parent never asks for it elsewhere."""
        raise OSError("the child's memory cap is only built for Windows")

    def _peak_memory() -> int:
        """Not available (0): no cap is set on this system, so no verdict needs it."""
        return 0


def _died_of_memory(exc: Exception, limit_mb: int) -> bool:
    """Whether *exc* ended a child capped at *limit_mb* because it ran out of memory."""
    if limit_mb <= 0:
        return False
    return isinstance(exc, MemoryError) or _peak_memory() >= limit_mb * _MEGABYTE * _MEMORY_SHARE


def _child_arguments(argv: Sequence[str]) -> tuple[str, str, int, str] | None:
    """``(stored, token, memory cap in MB or 0, file)`` from the child's command line, or ``None``."""
    match argv:
        case ["--format", stored, "--token", token, file]:
            megabytes = 0
        case ["--format", stored, "--token", token, "--memory-mb", digits, file] if (
            digits.isdigit() and int(digits) > 0
        ):
            megabytes = int(digits)
        case _:
            return None
    return (stored, token, megabytes, file) if stored in _CHILD_READERS and token else None


def _child(argv: Sequence[str]) -> int:
    """Read ``--format F --token T [--memory-mb N] FILE``; write its pages as JSON; the exit code.

    With ``--memory-mb`` the child limits its own memory first. A reading that fails for lack of
    it is told to the parent as ``TOO_HEAVY``; any other failure is raised, as before.
    """
    arguments = _child_arguments(argv)
    if arguments is None:
        return 2
    stored, token, megabytes, file = arguments
    global _token  # noqa: PLW0603 - the child's one run; set once, before any line is told
    _token = token
    try:
        if megabytes:
            _limit_memory(megabytes * _MEGABYTE)
        pages = _CHILD_READERS[stored](Path(file), _report)
    except DocumentRefusedError as exc:
        _tell_parent(f"{_REFUSED} {exc.reason}")
        return _EXIT_REFUSED
    except Exception as exc:
        if not _died_of_memory(exc, megabytes):
            raise
        _tell_parent(f"{_REFUSED} {TOO_HEAVY}")
        return _EXIT_REFUSED
    entries = [{_TEXT_KEY: text, _CONFIDENCE_KEY: confidence} for text, confidence in pages]
    sys.stdout.buffer.write(json.dumps(entries).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(_child(sys.argv[1:]))
