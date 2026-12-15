"""A document's text, one adapter per format (Plan 0088 D-9, Plan 0091, ADR 0034 and ADR 0042).

``EXTRACTORS`` is a closed table from a file extension to its extractor. Every file passes the
gate first (``document_gate``: its extension, its cap, its bytes). Markdown and text are then
read as UTF-8 (a BOM is accepted) here; every other format is parsed in a child process
(``python -I -m server.memory.document_extract --format <stored> --token <token> FILE``) killed
at its deadline, so a file built to hang, crash or bloat a parser stores nothing and never
touches the server's process. A text, Office, CSV or image file has a total time limit; a PDF
(read page by page, a page from its text layer or else by the OCR) and a recording have a
deadline per page or minute instead, bounded as a whole by their page or minute cap (ADR 0043
decision 4). Until such a child reports its first page or minute actually read, each window is
longer by ``settings.document_child_start_s``: the interpreter, the imports, the file's opening
and the OCR models' load come before that unit and are not a stall (Plan 0093 Task 14d). A PDF's
or a photograph's child also limits its own memory before it parses anything (a Windows Job
Object; ``settings.document_child_memory_mb``): a page too heavy for it ends the child and the
file is refused as ``TOO_HEAVY``, the server never touched. The cap is Windows-only until a
Linux host is measured (Pipec, Plan 0092 fix round 1): there the per-unit deadline and the pixel
caps remain. Every refusal carries a closed Spanish reason for the person at the terminal; nothing
here logs a text.

The child's protocol: the pages as JSON on stdout, a list of exactly ``{"text": <str>,
"confidence": <null or a number from 0 to 1>}`` objects (the confidence is the lowest OCR line
score of the page, null where no OCR read it); anything else is refused as unreadable. On stderr, ``<token> progress <done>
<total>`` lines as it goes (pages, or minutes of a recording) and, on a refusal, ``<token>
refused <reason>`` and the exit code ``_EXIT_REFUSED``. A PDF's child also writes ``<token> layer``
before it reads a page's text layer and ``<token> scan`` when it hands that page to the OCR: the
text layers of all pages share one ``EXTRACT_TIMEOUT_S`` in all (ADR 0043 decision 4), while the
OCR's pages keep only the window of a unit. A PDF that returns more pages than its cap is
refused as unreadable. The token is random for each run, so a
line a parser library prints (which may carry a file's words) can never pass for the protocol
and buy the child more time; any other stderr line is ignored.

A range (Plan 0093, ADR 0043 decision 8) is the same child asked for ``--first K --count N``: it
opens the file, counts the pages as before, and writes each of the N pages from K as soon as it
is read, one stdout line ``<token> unit <json>`` (``{"index", "text", "confidence", "ocr"}``,
the index from zero), with the same progress, ``layer``, ``scan`` and refusal lines on stderr.
``document_range.read_range`` is its parent inside the server (this module is only the child's
side of that protocol, and the entry point of the child); ``extract_text``, the synchronous
whole-file call of ``iroko-admin docs add``, is unchanged. A recording's range (Plan 0093 Task 6)
only decodes: each unit is one minute's raw PCM (16 kHz, mono, int16) in base64 as the unit's
``text`` (no confidence, no OCR), and the child never loads Whisper; the server's own process
hears the windows (``document_range_media.read_recording_range``).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import functools
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import time
from typing import IO, TYPE_CHECKING, Final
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

if TYPE_CHECKING:
    from types import TracebackType

    from pypdf import PageObject, PdfReader
    import pypdfium2 as pdfium

    from server.memory.document_scanned import ScannedPages

__all__ = [
    "CONFIDENCE_KEY",
    "DOUBTFUL_OCR_BELOW",
    "EXTRACTORS",
    "EXTRACT_TIMEOUT_S",
    "INDEX_KEY",
    "MAX_CHILD_OUTPUT",
    "MAX_FILE_BYTES",
    "MINUTES",
    "OCR_KEY",
    "READ_CHUNK",
    "STUB_LAYER_CHARS",
    "TEXT_KEY",
    "TOKEN_BYTES",
    "TOO_HEAVY",
    "UNIT_WORD",
    "ChildRun",
    "ChildWatch",
    "DocumentFileFormat",
    "DocumentRefusedError",
    "ExtractedText",
    "Extractor",
    "ReadPage",
    "clean_text",
    "exit_refusal",
    "extract_text",
    "progress_printer",
    "read_page",
    "read_utf8",
]

#: The largest Markdown or text file read.
MAX_FILE_BYTES: Final = 10_000_000
#: A page the OCR read with a lowest line score under this is «doubtful». It lives here, where a
#: page's confidence originates; the load report counts by it and the answer says it aloud.
#: Provisional (Pipec, 2026-12-01): the measured rule (every reading >= c has CER <= 5 %) gave
#: 0.99 on 123 synthetic frames because RapidOCR's line score barely separates good from bad
#: readings (correct 0.939-0.9996; wrong 0.9552 and 0.9994); 0.95 marks the moire-like readings
#: (CER 3-5 %). Recalibrated on real scans in Task 18.
DOUBTFUL_OCR_BELOW: Final = 0.95
#: A PDF page whose text layer is shorter than this (after stripping), and which draws a picture
#: over at least ``PICTURE_SHARE`` of its area, is a scan with a stamp («Pag. 3 de 9») in its
#: layer: the OCR reads it, not the stamp (Pipec's ruling, final review F5).
STUB_LAYER_CHARS: Final = 40
#: The share of a page's area a picture must cover for the page to count as an image.
PICTURE_SHARE: Final = 0.5
#: Seconds a text, Office, CSV or image child may run in all (a PDF and a recording have a
#: deadline per unit, ``settings.document_unit_stall_s``, plus ``settings.document_child_start_s``
#: until their first unit is read). Not ``Final``: a test shortens it.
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
# A PDF's child says when it starts a page's text layer and when it hands the page to the OCR.
_LAYER: Final = "layer"
_SCAN: Final = "scan"
# The two keys of each page the child writes on stdout, and no other.
TEXT_KEY: Final = "text"
CONFIDENCE_KEY: Final = "confidence"
# The child's output read at most: far above a 1,000-page text, far below the laptop's memory.
MAX_CHILD_OUTPUT: Final = 64_000_000
_MAX_LINE: Final = 4096
TOKEN_BYTES: Final = 16
# A long reading counts minutes for a recording and pages for the rest.
MINUTES: Final = frozenset({"audio", "video"})
READ_CHUNK: Final = 65_536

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

# A range (Plan 0093): the child's extra command-line flags, and the words of its stdout lines
# (``<token> unit <json>``; ``document_range`` is the parent that reads them).
_FIRST_FLAG: Final = "--first"
_COUNT_FLAG: Final = "--count"
UNIT_WORD: Final = "unit"
INDEX_KEY: Final = "index"
OCR_KEY: Final = "ocr"
# What a whole file's text is when a format has no pages: one unit, joined by a blank line.
_UNIT_JOIN: Final = "\n\n"
# A range's child lowers its own priority off Windows (the parent sets the Windows class).
_NICE_INCREMENT: Final = 10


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


def read_utf8(path: Path) -> str:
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
    return ExtractedText(format=rule.stored, pages=(read_utf8(path),))


def _child_command(
    path: Path, stored: str, token: str, unit_range: tuple[int, int] | None = None
) -> Sequence[str]:
    """The child that parses a file: this interpreter, isolated, running this module.

    On Windows a PDF's or a photograph's child is also told its memory cap in MB
    (``settings.document_child_memory_mb``); no other child, and no child on another system.
    With *unit_range*, ``(first, count)``, it reads only those units and writes each as it goes.
    """
    from server.settings import settings  # noqa: PLC0415 - the child never needs the settings

    capped = sys.platform == "win32" and stored in _CAPPED_FORMATS
    cap = [_MEMORY_FLAG, str(settings.document_child_memory_mb)] if capped else []
    span = (
        []
        if unit_range is None
        else [_FIRST_FLAG, str(unit_range[0]), _COUNT_FLAG, str(unit_range[1])]
    )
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
        *span,
        str(path),
    ]


def _drain(stream: IO[bytes], into: bytearray) -> None:
    """Read *stream* to its end into *into*, keeping at most ``MAX_CHILD_OUTPUT`` bytes."""
    while chunk := stream.read(READ_CHUNK):
        if len(into) <= MAX_CHILD_OUTPUT:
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
class ChildRun:
    """What the parent learnt from the child's stderr while it ran."""

    done: int = -1
    total: int | None = None
    refusal: str | None = None


def _window_s(rule: FormatRule) -> float:
    """Seconds the child of *rule* gets: for each unit it reports, or in all (no unit)."""
    from server.settings import settings  # noqa: PLC0415 - the child never needs the settings

    return settings.document_unit_stall_s if rule.per_unit else EXTRACT_TIMEOUT_S


def _start_allowance_s(rule: FormatRule) -> float:
    """Seconds a per-unit child gets on top of each window until its first unit is read; else 0."""
    from server.settings import settings  # noqa: PLC0415 - the child never needs the settings

    return settings.document_child_start_s if rule.per_unit else 0.0


def _credible(rule: FormatRule, run: ChildRun, done: int, total: int) -> bool:
    """Whether a child's report can be true: the parent does not trust it.

    ``done`` is within ``total``, ``total`` is within the rule's cap and, once reported, never
    changes. Since ``done`` must also rise to renew a window, a child gets at most ``max_units + 1``
    windows: the page or minute cap bounds the whole reading whatever the child says.
    """
    return done <= total <= rule.max_units and run.total in (None, total)


@dataclass
class _LayerClock:
    """The time a PDF's child spends reading text layers, one budget for the whole document.

    ADR 0043 decision 4: text-layer pages keep ``EXTRACT_TIMEOUT_S`` in all, however many there
    are; only the pages the OCR reads are followed by the window of a unit alone. The child tells
    when it starts a text layer (``layer``) and when it hands the page to the OCR (``scan``) or
    reports it done; the parent adds up what lies between. A child that never says ``layer`` is
    still bound by the unit window and the page cap.
    """

    watching: bool
    spent: float = 0.0
    since: float | None = None

    def hear(self, line: str) -> None:
        """Act on the child's ``layer`` or ``scan`` word; a child that is not a PDF's is not heard.

        Raises:
            DocumentRefusedError: ``TOO_SLOW`` when ``scan`` finds the budget used up.
        """
        if not self.watching:
            return
        if line == _LAYER:
            if self.since is None:  # a repeated start changes nothing
                self.since = time.monotonic()
        else:
            self.stop()

    def stop(self) -> None:
        """The text layer is done (or the page went to the OCR): its time is spent.

        Raises:
            DocumentRefusedError: ``TOO_SLOW`` when the text layers have used their budget.
        """
        if self.since is not None:
            self.spent += time.monotonic() - self.since
            self.since = None
        if self.spent > EXTRACT_TIMEOUT_S:
            raise DocumentRefusedError(TOO_SLOW)

    def limit(self, deadline: float) -> float:
        """*deadline*, or the moment the budget runs out while a text layer is being read."""
        if self.since is None:
            return deadline
        return min(deadline, self.since + EXTRACT_TIMEOUT_S - self.spent)


def _renews_window(
    rule: FormatRule, run: ChildRun, layers: _LayerClock, done: int, total: int
) -> bool:
    """Whether a progress report gives the child a new window (a per-unit child's next unit).

    A report also ends the text layer being read, whose time is then spent.

    Raises:
        DocumentRefusedError: ``TOO_SLOW`` for a report that is not credible or when the text
            layers have used their budget.
    """
    if not rule.per_unit:
        return False
    layers.stop()
    if not _credible(rule, run, done, total):
        raise DocumentRefusedError(TOO_SLOW)
    # A repeated report is not a unit done: it buys no time.
    return done > run.done


class ChildWatch:
    """The parent's reading of a child's stderr: its deadline, its reports and its refusal.

    One window for the whole run, or one per unit the child reports (``_window_s``), with a PDF's
    text layers sharing one budget (``_LayerClock``). A per-unit child's windows are longer by
    ``_start_allowance_s`` until it reports its first unit read (a report with ``done`` of 1 or
    more, whatever unit a range starts at; the ``(0, total)`` report of the pages counted is not
    one): its start-up, the file's opening and the OCR's load are not a stall. The allowance ends
    with that first report, so a child never gets it twice. Both followers, the synchronous one of
    ``extract_text`` and the async one of ``read_range``, feed it the child's lines and read the
    time that remains from it. Only a line that starts with the run's token is the protocol.
    """

    def __init__(self, rule: FormatRule, token: str, progress: Progress | None) -> None:
        """Start the first window.

        Args:
            rule: The format's rule: whether the child reports units, and their cap.
            token: The run's random token.
            progress: Told ``(done, total)`` as the child reports; ``None`` to tell no one.
        """
        self.run = ChildRun()
        self._rule = rule
        self._prefix = f"{token} "
        self._progress = progress
        self._layers = _LayerClock(watching=rule.per_unit)
        self._window_s = _window_s(rule)
        self._start_s = _start_allowance_s(rule)
        self._deadline = time.monotonic() + self._window()

    def _window(self) -> float:
        """The next window: one unit's, longer until the first unit has been read."""
        return self._window_s + (self._start_s if self.run.done < 1 else 0.0)

    def remaining(self) -> float:
        """Seconds left to the child, the text-layer budget counting while a layer is read."""
        return self._layers.limit(self._deadline) - time.monotonic()

    def grace(self) -> float:
        """Seconds a child whose output ended still has to exit (at least a hundredth)."""
        return max(self._deadline - time.monotonic(), 0.01)

    def hear(self, line: str) -> None:
        """Act on one stderr line of the child; a line without the token is ignored.

        Raises:
            DocumentRefusedError: ``TOO_SLOW`` for a report that cannot be true or when the text
                layers have used their budget.
        """
        if not line.startswith(self._prefix):
            return
        line = line.removeprefix(self._prefix)
        if (reported := _parse_progress(line)) is not None:
            done, total = reported
            renews = _renews_window(self._rule, self.run, self._layers, done, total)
            self.run.done = max(self.run.done, done)  # the first unit read ends the allowance
            self.run.total = total
            if renews:
                self._deadline = time.monotonic() + self._window()
            if self._progress is not None:
                self._progress(*reported)
        elif line in {_LAYER, _SCAN}:
            self._layers.hear(line)
        elif line.startswith(f"{_REFUSED} "):
            reason = line.removeprefix(f"{_REFUSED} ")
            self.run.refusal = reason if reason in _CHILD_REASONS else UNREADABLE


def _follow(
    child: subprocess.Popen[bytes], rule: FormatRule, token: str, progress: Progress | None
) -> ChildRun:
    """Follow the child's stderr until it ends; kill it at its deadline.

    A child of a rule with ``per_unit`` must report its first unit, and each next one, within
    the window: a report that goes further than the last one gives it a new window, silence past
    it is ``TOO_SLOW``, and so is a report that is not credible (``_credible``). The text layers
    of a PDF also share one budget in all (``_LayerClock``). Any other child has one window in
    all. Only a line that starts with the run's *token* is read as the protocol (``ChildWatch``).

    Raises:
        DocumentRefusedError: ``TOO_SLOW`` at the deadline or for a report that cannot be true.
    """
    assert child.stderr is not None  # noqa: S101 - Popen was given stderr=PIPE
    events: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_lines, args=(child.stderr, events), daemon=True).start()
    watch = ChildWatch(rule, token, progress)
    while True:
        remaining = watch.remaining()
        if remaining <= 0:
            raise DocumentRefusedError(TOO_SLOW)
        try:
            line = events.get(timeout=remaining)
        except queue.Empty:
            continue
        if line is None:
            break
        watch.hear(line)
    try:
        child.wait(timeout=watch.grace())
    except subprocess.TimeoutExpired as exc:
        raise DocumentRefusedError(TOO_SLOW) from exc
    return watch.run


def read_page(entry: object) -> ReadPage | None:
    """*entry* as a page when it is exactly ``{"text": <str>, "confidence": <null or 0..1>}``."""
    if not isinstance(entry, dict) or entry.keys() != {TEXT_KEY, CONFIDENCE_KEY}:
        return None
    text, confidence = entry[TEXT_KEY], entry[CONFIDENCE_KEY]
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
        page = read_page(entry)
        if page is None:
            raise DocumentRefusedError(UNREADABLE)
        pages.append(page)
    return pages


def exit_refusal(returncode: int | None, run: ChildRun) -> str | None:
    """Why a child that has ended is a refusal: its own closed reason, or a crash; else ``None``."""
    if returncode == _EXIT_REFUSED and run.refusal is not None:
        return run.refusal
    return UNREADABLE if returncode != 0 else None


def _in_child(path: Path, rule: FormatRule, progress: Progress | None) -> ExtractedText:
    """Parse *path* in the child; the parent reads only its JSON and its closed lines."""
    output = bytearray()
    token = secrets.token_hex(TOKEN_BYTES)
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
    if (refusal := exit_refusal(child.returncode, run)) is not None:
        raise DocumentRefusedError(refusal)
    if len(output) > MAX_CHILD_OUTPUT:
        raise DocumentRefusedError(UNREADABLE)
    pages = _pages_of(bytes(output))
    # The parent counts the pages itself: a child that returns more than the cap is not believed.
    # (A recording's units are minutes, not the pages it returns.)
    if rule.stored == "pdf" and len(pages) > rule.max_units:
        raise DocumentRefusedError(UNREADABLE)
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
        unit = "minuto" if rule_for(path).stored in MINUTES else "página"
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


class _PagePictures:
    """The PDF opened by PDFium, only once a page with a short text layer asks (a text PDF with
    long layers never opens it), to tell whether a picture covers most of a page.

    Only the pictures' bounds are read: no page is rendered and no pixel is copied.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._document: pdfium.PdfDocument | None = None

    def __enter__(self) -> _PagePictures:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        if self._document is not None:
            self._document.close()
            self._document = None

    def mostly_a_picture(self, index: int) -> bool:
        """Whether the pictures of page *index* (from zero) cover ``PICTURE_SHARE`` of its area.

        Raises:
            DocumentRefusedError: ``UNREADABLE`` when PDFium cannot open the file or the page.
        """
        import pypdfium2 as pdfium  # noqa: PLC0415 - only the child parses
        import pypdfium2.raw as pdfium_raw  # noqa: PLC0415 - only the child parses

        try:
            if self._document is None:
                self._document = pdfium.PdfDocument(self._path)
            page = self._document[index]
            try:
                width, height = page.get_size()
                covered = 0.0
                for picture in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE]):
                    left, bottom, right, top = picture.get_bounds()
                    covered += max(right - left, 0.0) * max(top - bottom, 0.0)
            finally:
                page.close()
        except pdfium.PdfiumError as exc:
            raise DocumentRefusedError(UNREADABLE) from exc
        # pypdfium2 gives the size and bounds untyped (Any): the share is compared as floats.
        return bool(width > 0 and height > 0 and covered >= PICTURE_SHARE * width * height)


def _open_pdf(path: Path, progress: Progress) -> tuple[PdfReader, int]:
    """A PDF opened by pypdf, its pages counted and told, its guards run; with its page count.

    The checks run in this order: encrypted; more than 1,000 pages; active content, always.
    Progress is told as soon as the pages are counted, before the active-content check, so the
    parent follows its deadline from the first report.

    Raises:
        DocumentRefusedError: ``NO_TEXT`` (encrypted), ``TOO_MANY_PAGES`` or ``ACTIVE``.
    """
    from pypdf import PdfReader, overwrite_configuration  # noqa: PLC0415 - only the child parses

    overwrite_configuration(
        zlib_maximum_output_length=_MAX_DECOMPRESSED_BYTES,
        maximum_declared_stream_length=_MAX_DECOMPRESSED_BYTES,
    )
    from server.memory.document_scanned import MAX_SCANNED_PAGES  # noqa: PLC0415 - loads numpy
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
    return reader, total


def _read_pdf_page(
    page: PageObject, index: int, scanned: ScannedPages, pictures: _PagePictures
) -> tuple[ReadPage, bool]:
    """One page, from its text layer if it has one, else by the OCR; and whether the OCR path ran.

    Each page keeps its text when it has any; a page with none is rendered and read by the OCR,
    and so is a page whose layer is only a stamp (under ``STUB_LAYER_CHARS``) over a picture that
    covers most of it (a scan stamped «Pag. 3 de 9»), the stamp staying when the OCR reads nothing.
    The parent hears ``layer`` before the text layer and ``scan`` before the OCR.
    """
    _tell_parent(_LAYER)  # the parent budgets the text layers of all pages together
    layer = (page.extract_text() or "").strip()
    if layer and not (len(layer) < STUB_LAYER_CHARS and pictures.mostly_a_picture(index)):
        return (layer, None), False
    _tell_parent(_SCAN)  # from here the page is the OCR's: only its unit window counts
    read = scanned.read(index)
    # A stamp over a scan the OCR finds nothing in is still the page's only text.
    return (read if read[0] or not layer else (layer, None)), True


def _pdf_pages(path: Path, progress: Progress) -> Sequence[ReadPage]:
    """A PDF's pages, each from its text layer or else read by the OCR (ADR 0043 decision 1).

    A text-layer page has no confidence; a page the OCR read has its lowest line score.
    The guards are ``_open_pdf``'s and the pages are ``_read_pdf_page``'s. No code in an image
    is ever looked for, decoded or followed, and none refuses the PDF. Progress is told after
    every page, so the parent follows its deadline per page.

    Raises:
        DocumentRefusedError: A guard's reason, or ``NO_TEXT`` when no page has any text.
    """
    from server.memory.document_scanned import ScannedPages  # noqa: PLC0415 - loads numpy

    reader, total = _open_pdf(path, progress)
    pages: list[ReadPage] = []
    with ScannedPages(path) as scanned, _PagePictures(path) as pictures:
        for index, page in enumerate(reader.pages):
            pages.append(_read_pdf_page(page, index, scanned, pictures)[0])
            progress(index + 1, total)
    if not any(text for text, _confidence in pages):
        raise DocumentRefusedError(NO_TEXT)
    return pages


type _UnitEmitter = Callable[[int, ReadPage, bool], None]


def _pdf_range(path: Path, first: int, count: int, progress: Progress, emit: _UnitEmitter) -> None:
    """The pages *first* to *first + count - 1* of a PDF, each handed to *emit* as it is read.

    The same guards and pages as ``_pdf_pages``, but only the pages of the range, clipped at the
    last one (``document_scanned.page_range``). Whether the whole document has any text is not
    asked here: a batch of blank pages is normal, and the worker judges the units it staged.
    Progress is told once the pages are counted, then after every page, by its absolute number,
    so the parent's window renews for each page of the batch.

    Args:
        path: A PDF the gate accepted.
        first: The first page of the batch, from zero.
        count: How many pages the batch holds.
        progress: Told ``(done, total)``.
        emit: Told each page's index, its ``ReadPage`` and whether the OCR path read it.

    Raises:
        DocumentRefusedError: A guard's reason (``_open_pdf``).
    """
    from server.memory.document_scanned import ScannedPages, page_range  # noqa: PLC0415

    reader, total = _open_pdf(path, progress)
    with ScannedPages(path) as scanned, _PagePictures(path) as pictures:
        for index in page_range(first, count, total):
            page, ocr = _read_pdf_page(reader.pages[index], index, scanned, pictures)
            emit(index, page, ocr)
            progress(index + 1, total)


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


@dataclass(frozen=True)
class _ChildArguments:
    """What the child's command line says: the format, the run's token, its limits and its file."""

    stored: str
    token: str
    memory_mb: int
    file: str = field(repr=False)
    unit_range: tuple[int, int] | None = None


def _whole(digits: str, *, above_zero: bool = False) -> bool:
    """Whether *digits* is a whole number written in ASCII digits (and above zero if asked)."""
    return digits.isascii() and digits.isdigit() and (int(digits) > 0 or not above_zero)


# The flags that may come before the file, in the only orders the parent writes them.
_OPTION_ORDERS: Final = (
    (),
    (_MEMORY_FLAG,),
    (_FIRST_FLAG, _COUNT_FLAG),
    (_MEMORY_FLAG, _FIRST_FLAG, _COUNT_FLAG),
)


def _child_options(options: Sequence[str]) -> tuple[int, tuple[int, int] | None] | None:
    """``(memory cap in MB or 0, (first, count) or None)`` from the flags before the file.

    ``None`` for an odd number of words, an order the parent never writes, or a number that
    is not a whole one (a memory cap and a count are above zero).
    """
    keys = tuple(options[::2])
    if len(options) % 2 or keys not in _OPTION_ORDERS:
        return None
    given = dict(zip(keys, options[1::2], strict=True))
    megabytes = given.get(_MEMORY_FLAG, "1")
    first, count = given.get(_FIRST_FLAG, "0"), given.get(_COUNT_FLAG, "1")
    if not (
        _whole(megabytes, above_zero=True) and _whole(first) and _whole(count, above_zero=True)
    ):
        return None
    unit_range = (int(first), int(count)) if _FIRST_FLAG in given else None
    return (int(megabytes) if _MEMORY_FLAG in given else 0), unit_range


def _child_arguments(argv: Sequence[str]) -> _ChildArguments | None:
    """The child's arguments from its command line, or ``None`` when it is not a valid one.

    ``--format F --token T [--memory-mb N] [--first K --count N] FILE``.
    """
    match argv:
        case ["--format", stored, "--token", token, *options, file] if (
            stored in _CHILD_READERS and token
        ):
            parsed = _child_options(options)
            if parsed is not None:
                return _ChildArguments(stored, token, parsed[0], file, parsed[1])
    return None


def _lower_priority() -> None:
    """Lower this process's scheduling priority off Windows (a range's child, ``os.nice``).

    On Windows the parent started the child in the below-normal priority class already, and the
    venv's launcher passes it on to the interpreter that reads, so there is nothing to do.
    """
    if sys.platform != "win32":
        os.nice(_NICE_INCREMENT)


def _tell_unit(index: int, page: ReadPage, ocr: bool) -> None:
    """Write one unit to stdout as soon as it is read: ``<token> unit <json>``, one line.

    The JSON escapes every line break, so the unit is exactly one line whatever its text.
    """
    text, confidence = page
    entry = {INDEX_KEY: index, TEXT_KEY: text, CONFIDENCE_KEY: confidence, OCR_KEY: ocr}
    sys.stdout.buffer.write(f"{_token} {UNIT_WORD} {json.dumps(entry)}\n".encode())
    sys.stdout.buffer.flush()


def _whole_unit(stored: str, path: Path, first: int) -> None:
    """A format without pages: its whole text is the unit 0, written when *first* is 0."""
    if first > 0:
        return
    pages = _CHILD_READERS[stored](path, _report)
    scores = [confidence for _text, confidence in pages if confidence is not None]
    text = _UNIT_JOIN.join(text for text, _confidence in pages)
    _tell_unit(0, (text, min(scores) if scores else None), stored == "image")


def _media_range(path: Path, first: int, count: int) -> None:
    """The minutes *first* to *first + count - 1* of a recording, each written as it is decoded.

    Audio contract: each unit's ``text`` is the minute's raw PCM, 16 kHz, mono, int16 (no WAV
    header), base64-encoded. No Whisper is loaded here.
    """
    from server.memory.document_media import media_windows  # noqa: PLC0415 - loads PyAV only

    def emit(index: int, pcm: bytes) -> None:
        _tell_unit(index, (base64.b64encode(pcm).decode("ascii"), None), False)

    media_windows(path, first, count, progress=_report, emit=emit)


def _stream_units(stored: str, path: Path, unit_range: tuple[int, int]) -> None:
    """Read the units of *unit_range* and write each one as it is read."""
    first, count = unit_range
    if stored == "pdf":
        _pdf_range(path, first, count, _report, _tell_unit)
    elif stored in MINUTES:
        _media_range(path, first, count)
    else:
        _whole_unit(stored, path, first)


def _child(argv: Sequence[str]) -> int:
    """Read ``--format F --token T [--memory-mb N] [--first K --count N] FILE``; the exit code.

    A whole reading writes its pages as JSON when it is done. A range lowers its own priority
    off Windows and writes each unit as it is read (``_stream_units``). With ``--memory-mb`` the
    child limits its own memory first. A reading that fails for lack of it is told to the parent
    as ``TOO_HEAVY``; any other failure is raised, as before.
    """
    arguments = _child_arguments(argv)
    if arguments is None:
        return 2
    global _token  # noqa: PLW0603 - the child's one run; set once, before any line is told
    _token = arguments.token
    try:
        if arguments.memory_mb:
            _limit_memory(arguments.memory_mb * _MEGABYTE)
        if arguments.unit_range is not None:
            _lower_priority()
            _stream_units(arguments.stored, Path(arguments.file), arguments.unit_range)
            return 0
        pages = _CHILD_READERS[arguments.stored](Path(arguments.file), _report)
    except DocumentRefusedError as exc:
        _tell_parent(f"{_REFUSED} {exc.reason}")
        return _EXIT_REFUSED
    except Exception as exc:
        if not _died_of_memory(exc, arguments.memory_mb):
            raise
        _tell_parent(f"{_REFUSED} {TOO_HEAVY}")
        return _EXIT_REFUSED
    entries = [{TEXT_KEY: text, CONFIDENCE_KEY: confidence} for text, confidence in pages]
    sys.stdout.buffer.write(json.dumps(entries).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(_child(sys.argv[1:]))
