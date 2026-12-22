"""Cutting a document's text into sections under the embedding window (Plan 0088 D-10).

A block is a Markdown heading's text (with its heading path), a paragraph of plain text, or a page
of a PDF (which then names its page number; a section never spans two pages). A block within the cap is one section; a longer one is cut at its blank lines, a
paragraph still too long at its sentence ends, a sentence still too long at its spaces, and the
pieces are packed in order up to the cap. Whitespace inside a paragraph is collapsed; no word is
lost. A recording's transcript is cut shorter, at its sentence ends alone, so that it can be read
aloud (``AUDIO_SECTION_MAX_CHARS``); a section passes that cap to keep a warning with what it
governs, by the markers the answer reads (``LEAD_MARKERS``, ``RUN_MARKERS``). Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import TYPE_CHECKING, Final

from server.memory.document_clean import clean_document
from server.memory.document_extract import MINUTES, DocumentRefusedError
from server.memory.document_office import CELL_SEPARATOR
from server.memory.document_store import NewSection
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from server.memory.document_extract import ExtractedText

__all__ = [
    "AUDIO_SECTION_MAX_CHARS",
    "LEAD_MARKERS",
    "MAX_PDF_SECTIONS",
    "MAX_SECTIONS",
    "PATH_JOIN",
    "ROW_SEPARATOR",
    "RUN_MARKERS",
    "SECTION_MAX_CHARS",
    "TABLE_FORMATS",
    "TABLE_ROW_MAX_CHARS",
    "TABLE_SECTION_MAX_CHARS",
    "TOO_LONG",
    "cut_sections",
    "holds_a_marker",
    "max_sections",
    "split_body",
]

#: Characters per section: 433 tokens at the lowest ratio measured (2.77), under 512 (Task B0).
SECTION_MAX_CHARS: Final = 1200
#: A sheet's or a CSV's section cap: figures tokenize at about 2 characters per token (a
#: 1,092-character numeric section passed 512 tokens; 1,050 fit; hardware, 2026-11-30).
TABLE_SECTION_MAX_CHARS: Final = 800
#: A table row longer than the table cap stays whole up to this, the stored cap (migration 023
#: CHECKs a section body to 1,200 characters); above it the row is cut at its cells (Plan 0092
#: Task 9b).
TABLE_ROW_MAX_CHARS: Final = SECTION_MAX_CHARS
#: A recording's section cap (Plan 0094 F-17): a voice note kept as one long section was never
#: read aloud. Equal to the answer's lead-in cap (``document_answer._LEAD_IN_MAX_CHARS``, not
#: imported: that module imports this one; a test pins the two). A section passes it only to keep
#: a warning with what it governs, or to hold one longer sentence.
AUDIO_SECTION_MAX_CHARS: Final = 160
#: The most sections one document may have. Not ``Final``: a test lowers it.
MAX_SECTIONS: int = 2000
#: A PDF's own cap: a 750-page scan gives about 2,250 sections, and it must not be refused after
#: its OCR (Pipec, 2026-11-30). A text-layer PDF stops at 200 pages, far below either cap.
MAX_PDF_SECTIONS: int = 4000


def max_sections(stored: str) -> int:
    """The most sections a document of the stored format *stored* may have."""
    return MAX_PDF_SECTIONS if stored == "pdf" else MAX_SECTIONS


# The heading column's own cap (migration 023); a deeper path keeps its last characters.
_MAX_HEADING: Final = 400
_HEADING: Final = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_BLANK_LINES: Final = re.compile(r"\n\s*\n")
_SENTENCE_END: Final = re.compile(r"(?<=[.!?…])\s+")
#: The refusal of a document with more sections than ``max_sections`` allows.
TOO_LONG: Final = "Ese documento es demasiado largo; no lo guardo."
#: What joins the headings of a section's path (the outline of a document splits it again).
PATH_JOIN: Final = " > "
#: What joins the rows (or paragraphs) of a body: a blank line.
ROW_SEPARATOR: Final = "\n\n"


#: Formats whose every line is a unit (a table row, a Word paragraph): never folded or cut.
_LINE_UNITS: Final = frozenset({"csv", "xlsx", "docx"})
#: Formats cut at ``TABLE_SECTION_MAX_CHARS``.
TABLE_FORMATS: Final = frozenset({"csv", "xlsx"})

# The sentence that governs the one quoted (ADR 0043 decision 5): these closed markers (folded,
# whole words) make the previous sentence a lead-in; so does a line ending in «:» or a short
# heading line.
LEAD_MARKERS: Final = (
    "no",
    "nunca",
    "jamas",
    "prohibido",
    "evite",
    "no debe",
    "advertencia",
    "precaucion",
    "peligro",
    "contraindicado",
    "excepto",
    "salvo",
)
# The markers that govern from a distance in the same paragraph (a whole run is then quoted): a
# prohibition over what follows. A bare «no», «excepto» or «salvo» acts inside its own sentence.
RUN_MARKERS: Final = (
    "nunca",
    "jamas",
    "prohibido",
    "evite",
    "no debe",
    "advertencia",
    "precaucion",
    "peligro",
    "contraindicado",
)


#: Folded phrases that open a sentence limiting the one before it («Salvo si tiene fiebre.»):
#: that exception is never left out of what is read (Plan 0094). A sentence that only starts like
#: one («Siempre que llueve, el patio se inunda.») is read along too; a long one can then turn a
#: quotation into the pointer to the page.
TRAILING_OPENERS: Final = (
    "salvo",
    "excepto",
    "a menos que",
    "a no ser que",
    "con excepcion de",
    "con excepcion del",
    "menos si",
    "menos cuando",
    "pero no",
    "pero nunca",
    "pero solo",
    "no si",
    "no cuando",
    "solo si",
    "solo cuando",
    "siempre que",
    "siempre y cuando",
    "unless",
    "except",
)
# An opener may come after «y», «eso sí» or «ojo».
_OPENING: Final = re.compile(rf"(?:(?:y|eso si|ojo) )*(?:{'|'.join(TRAILING_OPENERS)}) ")


# Any punctuation and list marks before the words of a sentence: «1.», «2)», «b)», «a.».
_BEFORE_WORDS: Final = re.compile(
    r"^[\W_]*(?:(?:\d{1,3}[.)]|[^\W\d_]\)|[^\W\d_]\.(?=\s|$))[\W_]*)*"
)
# What may be said alone between a sentence and the one that limits it (folded).
_INTERJECTIONS: Final = frozenset({"", "ojo", "eso si", "importante"})


def stands_between(text: str) -> bool:
    """Whether no sentence of *text* says anything of its own: each is a list mark, «Ojo», «Eso
    sí», «Importante» or punctuation alone."""
    return all(
        normalize_spanish(_BEFORE_WORDS.sub("", sentence)) in _INTERJECTIONS
        for sentence in _SENTENCE_END.split(text)
    )


def limits_the_previous(text: str) -> bool:
    """Whether the first sentence of *text* that says something starts with one of
    ``TRAILING_OPENERS`` (whole words, folded), a list mark before it aside."""
    said = next((s for s in _SENTENCE_END.split(text) if not stands_between(s)), "")
    return _OPENING.match(f"{normalize_spanish(_BEFORE_WORDS.sub('', said))} ") is not None


def holds_a_marker(text: str, markers: Sequence[str]) -> bool:
    """Whether *text* holds one of *markers* as whole words (case and accents folded)."""
    padded = f" {normalize_spanish(text)} "
    return any(f" {marker} " in padded for marker in markers)


def _paragraphs(block: str, *, by_line: bool = False) -> list[str]:
    """The block's paragraphs (or lines), whitespace collapsed, empty ones dropped."""
    units = block.splitlines() if by_line else _BLANK_LINES.split(block)
    return [" ".join(p.split()) for p in units if p.strip()]


def _pieces(paragraph: str, max_chars: int) -> Iterator[str]:
    """A paragraph as pieces within *max_chars*: sentences, then words, then characters."""
    if len(paragraph) <= max_chars:
        yield paragraph
        return
    for sentence in _SENTENCE_END.split(paragraph):
        if len(sentence) <= max_chars:
            yield sentence
            continue
        for word in sentence.split(" "):
            for start in range(0, len(word), max_chars):
                yield word[start : start + max_chars]


def _row_pieces(row: str, ceiling: int) -> Iterator[str]:
    """A row longer than *ceiling* as pieces within it, cut at its cell boundaries.

    Each piece after the first starts with the row's first cell (it names the row); a cell
    longer than the room left is cut like a paragraph.
    """
    cells = row.split(CELL_SEPARATOR)
    first_cell = _pieces(cells[0], ceiling)
    *head, current = first_cell
    yield from head
    prefix = f"{cells[0]}{CELL_SEPARATOR}" if len(cells[0]) * 2 < ceiling else ""
    for cell in cells[1:]:
        for part in _pieces(cell, ceiling - len(prefix)):
            if len(current) + len(CELL_SEPARATOR) + len(part) <= ceiling:
                current = f"{current}{CELL_SEPARATOR}{part}"
            else:
                yield current
                current = f"{prefix}{part}"
    yield current


def _pack(pieces: Iterator[str], max_chars: int, glue: str) -> list[str]:
    """Join consecutive pieces with *glue* while the result stays within *max_chars*."""
    packed: list[str] = []
    for piece in pieces:
        if packed and len(packed[-1]) + len(glue) + len(piece) <= max_chars:
            packed[-1] = f"{packed[-1]}{glue}{piece}"
        else:
            packed.append(piece)
    return packed


def split_body(
    block: str, max_chars: int, *, by_line: bool = False, keep_rows: bool = False
) -> list[str]:
    """Cut one block of text into bodies within *max_chars* (blank lines, sentences, words).

    Args:
        block: The text of one block.
        max_chars: The cap.
        by_line: Every line is its own paragraph (a table's rows), kept apart by a blank line.
        keep_rows: A line longer than the cap stays whole as a body of its own (a table row
            names its figures: cut, its pieces lose their columns), up to ``TABLE_ROW_MAX_CHARS``;
            a longer one is cut at its cells, each piece starting with the row's first cell.

    Returns:
        The bodies, in order; empty when the block holds no text.
    """
    paragraphs = _paragraphs(block, by_line=by_line)
    whole = ROW_SEPARATOR.join(paragraphs)
    if len(whole) <= max_chars:
        return [whole] if whole else []
    bodies: list[str] = []
    for paragraph in paragraphs:
        glue = " "
        if not keep_rows:
            pieces = _pieces(paragraph, max_chars)
        elif len(paragraph) <= TABLE_ROW_MAX_CHARS:
            pieces = iter([paragraph])
        else:
            pieces = _row_pieces(paragraph, TABLE_ROW_MAX_CHARS)
        bodies += _pack(pieces, max_chars, glue)
    return _pack(iter(bodies), max_chars, ROW_SEPARATOR)


def _leads(sentence: str) -> bool:
    """Whether the sentence governs the next one: it ends in «:» or holds a ``LEAD_MARKERS``
    word."""
    return sentence.endswith(":") or holds_a_marker(sentence, LEAD_MARKERS)


def _goes_with(sentence: str, following: str) -> bool:
    """Whether the two are read as one: the first governs the second, or the second limits it."""
    return _leads(sentence) or limits_the_previous(following)


def _with_what_it_needs(body: list[str], piece: str, max_chars: int) -> list[str]:
    """Take from the end of a full *body* the sentences *piece* goes with, and return both.

    Those that govern it, and the one it limits (with its own). The chain is taken from the
    nearest sentence back, while it fits with *piece* in *max_chars*. The whole body never moves:
    with *piece* it would have fitted, so *piece* would be in it.
    """
    opening = [piece]
    while _goes_with(body[-1], opening[0]) and len(" ".join([body[-1], *opening])) <= max_chars:
        opening.insert(0, body.pop())
    return opening


def _with_limits_whole(pieces: Iterator[str], max_chars: int) -> Iterator[str]:
    """The pieces, one that limits joined with what stands between it and the sentence it
    limits (a list mark, «¡Ojo!»), when they fit in *max_chars*."""
    held: list[str] = []
    for piece in pieces:
        if stands_between(piece):
            held.append(piece)
            continue
        joined = " ".join([*held, piece])
        if len(joined) <= max_chars and limits_the_previous(piece):
            yield joined
        else:
            yield from held
            yield piece
        held = []
    yield from held


def _spoken_bodies(block: str, max_chars: int) -> list[str]:
    """A block of a transcript as bodies of whole sentences.

    Sentences are packed up to ``AUDIO_SECTION_MAX_CHARS``; a longer one is a body of its own,
    cut only past *max_chars*, so an exception inside one sentence never leaves what it excepts.
    A body passes the short cap, up to *max_chars*, where the answer would read a warning with
    what follows it: once it holds a ``RUN_MARKERS`` word, to the end of the block; and for the
    sentence after one, of any length, that ends in «:» or holds a ``LEAD_MARKERS`` word; and for
    a sentence that limits the previous one (``limits_the_previous``). A full body hands to the
    new body the sentences the next one goes with, as many as fit with it.

    Two cuts can still part a sentence from what goes with it: a chain that does not fit in
    *max_chars*; and a ``RUN_MARKERS`` word said further back, when the body is full before the
    run ends.
    """
    sentences = _SENTENCE_END.split(" ".join(block.split()))
    short = min(max_chars, AUDIO_SECTION_MAX_CHARS)
    bodies: list[list[str]] = []
    running = False  # the open body holds a marker that governs the rest of the block
    pieces = (p for sentence in sentences for p in split_body(sentence, max_chars))
    for piece in _with_limits_whole(pieces, max_chars):
        cap = max_chars if running or (bodies and _goes_with(bodies[-1][-1], piece)) else short
        if bodies and len(" ".join([*bodies[-1], piece])) <= cap:
            bodies[-1].append(piece)
            added = [piece]
        else:
            added = _with_what_it_needs(bodies[-1], piece, max_chars) if bodies else [piece]
            bodies.append(added)
            running = False
        running = running or any(holds_a_marker(said, RUN_MARKERS) for said in added)
    return [" ".join(body) for body in bodies]


def _markdown_blocks(text: str) -> Iterator[tuple[str, str]]:
    """``(heading path, text)`` of each heading's block, in order."""
    path: list[tuple[int, str]] = []
    lines: list[str] = []

    def heading() -> str:
        return PATH_JOIN.join(title for _, title in path)[-_MAX_HEADING:]

    for line in text.splitlines():
        if match := _HEADING.match(line):
            yield heading(), "\n".join(lines)
            depth = len(match.group(1))
            path = [(d, t) for d, t in path if d < depth] + [(depth, match.group(2))]
            lines = []
        else:
            lines.append(line)
    yield heading(), "\n".join(lines)


@dataclass(frozen=True)
class _Block:
    """One block of text and where it came from: its heading path, its PDF page (1-based, or
    ``None``) and the lowest OCR line score of its page (or ``None`` when no OCR read it)."""

    heading: str
    text: str = field(repr=False)
    page: int | None = None
    confidence: float | None = None


def _markdown_text_blocks(text: str) -> Iterator[_Block]:
    for heading, block in _markdown_blocks(text):
        yield _Block(heading, block)


def _paragraph_blocks(text: str) -> list[str]:
    """A text file's paragraphs; one that limits the paragraph before it stays with it, and with
    the list marks between them. Joined once at the end: the work grows with the text."""
    blocks: list[list[str]] = []
    for paragraph in _BLANK_LINES.split(text):
        if blocks and limits_the_previous(paragraph):
            start = len(blocks) - 1
            # A block of several paragraphs always says something of its own.
            while start and len(blocks[start]) == 1 and stands_between(blocks[start][0]):
                start -= 1
            limited = blocks[start]
            for between in blocks[start + 1 :]:
                limited.extend(between)
            limited.append(paragraph)
            del blocks[start + 1 :]
        else:
            blocks.append([paragraph])
    return [ROW_SEPARATOR.join(block) for block in blocks]


def _blocks(text: ExtractedText) -> Iterator[_Block]:
    """The blocks of a document, in reading order. A PDF block is one page, never two."""
    match text.format:
        case "md":
            yield from _markdown_text_blocks(text.pages[0])
        case "txt":
            for paragraph in _paragraph_blocks(text.pages[0]):
                yield _Block("", paragraph)
        case "docx" | "xlsx":
            # A Word body keeps its headings as Markdown; each sheet starts with `## <title>`.
            for page in text.pages:
                yield from _markdown_text_blocks(page)
        case "pdf":
            pages = zip(clean_document(text).pages, text.confidences, strict=True)
            for number, (page, confidence) in enumerate(pages, start=1):
                yield _Block("", page, number, confidence)
        case "image":
            for page, confidence in zip(text.pages, text.confidences, strict=True):
                yield _Block("", page, None, confidence)
        case "csv" | "audio" | "video":
            for page in text.pages:
                yield _Block("", page)


def cut_sections(text: ExtractedText, *, max_chars: int) -> list[NewSection]:
    """Cut a document's text into sections, positions from 0.

    A PDF's sections never span pages: each holds one page's text and carries that page as its
    ``page_from`` and ``page_to``. A section read by the OCR (a scanned PDF page, a photograph)
    carries the lowest line score of its page as ``ocr_confidence``; every other section has no
    page and no confidence. A recording's (``audio``, ``video``) sections hold whole sentences
    up to ``AUDIO_SECTION_MAX_CHARS``; a longer sentence is alone, and a warning stays with what
    it governs, both up to *max_chars*.

    Args:
        text: The extracted text.
        max_chars: The section cap (``SECTION_MAX_CHARS`` in production).

    Returns:
        The sections, in reading order.

    Raises:
        DocumentRefusedError: If the document has more sections than ``max_sections`` allows.
    """
    by_line = text.format in _LINE_UNITS
    is_table = text.format in TABLE_FORMATS
    is_spoken = text.format in MINUTES
    if is_table:
        max_chars = min(max_chars, TABLE_SECTION_MAX_CHARS)
    sections = [
        NewSection(
            position=0,
            heading=block.heading,
            body=body,
            page_from=block.page,
            page_to=block.page,
            ocr_confidence=block.confidence,
        )
        for block in _blocks(text)
        for body in (
            _spoken_bodies(block.text, max_chars)
            if is_spoken
            else split_body(block.text, max_chars, by_line=by_line, keep_rows=is_table)
        )
    ]
    if len(sections) > max_sections(text.format):
        raise DocumentRefusedError(TOO_LONG)
    return [replace(section, position=i) for i, section in enumerate(sections)]
