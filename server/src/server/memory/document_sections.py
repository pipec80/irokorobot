"""Cutting a document's text into sections under the embedding window (Plan 0088 D-10).

A block is a Markdown heading's text (with its heading path), a paragraph of plain text, or a page
of a PDF (which then names its page number; a section never spans two pages). A block within the cap is one section; a longer one is cut at its blank lines, a
paragraph still too long at its sentence ends, a sentence still too long at its spaces, and the
pieces are packed in order up to the cap. Whitespace inside a paragraph is collapsed; no word is
lost. Pure: no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import TYPE_CHECKING, Final

from server.memory.document_clean import clean_document
from server.memory.document_extract import DocumentRefusedError
from server.memory.document_store import NewSection

if TYPE_CHECKING:
    from collections.abc import Iterator

    from server.memory.document_extract import ExtractedText

__all__ = [
    "MAX_PDF_SECTIONS",
    "MAX_SECTIONS",
    "SECTION_MAX_CHARS",
    "TABLE_SECTION_MAX_CHARS",
    "cut_sections",
    "max_sections",
    "split_body",
]

#: Characters per section: 433 tokens at the lowest ratio measured (2.77), under 512 (Task B0).
SECTION_MAX_CHARS: Final = 1200
#: A sheet's or a CSV's section cap: figures tokenize at about 2 characters per token (a
#: 1,092-character numeric section passed 512 tokens; 1,050 fit; hardware, 2026-11-30).
TABLE_SECTION_MAX_CHARS: Final = 800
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
_TOO_LONG: Final = "Ese documento es demasiado largo; no lo guardo."
_PATH_JOIN: Final = " > "


#: Formats whose every line is a unit (a table row, a Word paragraph): never folded or cut.
_LINE_UNITS: Final = frozenset({"csv", "xlsx", "docx"})
#: Formats cut at ``TABLE_SECTION_MAX_CHARS``.
_TABLES: Final = frozenset({"csv", "xlsx"})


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


def _pack(pieces: Iterator[str], max_chars: int, glue: str) -> list[str]:
    """Join consecutive pieces with *glue* while the result stays within *max_chars*."""
    packed: list[str] = []
    for piece in pieces:
        if packed and len(packed[-1]) + len(glue) + len(piece) <= max_chars:
            packed[-1] = f"{packed[-1]}{glue}{piece}"
        else:
            packed.append(piece)
    return packed


def split_body(block: str, max_chars: int, *, by_line: bool = False) -> list[str]:
    """Cut one block of text into bodies within *max_chars* (blank lines, sentences, words).

    Args:
        block: The text of one block.
        max_chars: The cap.
        by_line: Every line is its own paragraph (a table's rows), kept apart by a blank line.

    Returns:
        The bodies, in order; empty when the block holds no text.
    """
    paragraphs = _paragraphs(block, by_line=by_line)
    whole = "\n\n".join(paragraphs)
    if len(whole) <= max_chars:
        return [whole] if whole else []
    bodies: list[str] = []
    for paragraph in paragraphs:
        glue = " "
        bodies += _pack(_pieces(paragraph, max_chars), max_chars, glue)
    return _pack(iter(bodies), max_chars, "\n\n")


def _markdown_blocks(text: str) -> Iterator[tuple[str, str]]:
    """``(heading path, text)`` of each heading's block, in order."""
    path: list[tuple[int, str]] = []
    lines: list[str] = []

    def heading() -> str:
        return _PATH_JOIN.join(title for _, title in path)[-_MAX_HEADING:]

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


def _blocks(text: ExtractedText) -> Iterator[_Block]:
    """The blocks of a document, in reading order. A PDF block is one page, never two."""
    match text.format:
        case "md":
            yield from _markdown_text_blocks(text.pages[0])
        case "txt":
            for paragraph in _BLANK_LINES.split(text.pages[0]):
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
    page and no confidence.

    Args:
        text: The extracted text.
        max_chars: The section cap (``SECTION_MAX_CHARS`` in production).

    Returns:
        The sections, in reading order.

    Raises:
        DocumentRefusedError: If the document has more sections than ``max_sections`` allows.
    """
    by_line = text.format in _LINE_UNITS
    if text.format in _TABLES:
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
        for body in split_body(block.text, max_chars, by_line=by_line)
    ]
    if len(sections) > max_sections(text.format):
        raise DocumentRefusedError(_TOO_LONG)
    return [replace(section, position=i) for i, section in enumerate(sections)]
