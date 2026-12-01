"""Cleaning a PDF's page text before it is cut into sections (Plan 0092, ADR 0043 decision 2).

Lines repeated on more than half of the pages, and on at least three (a running header, a
«Página 3 de 120» footer), are dropped, and a word hyphenated across two lines of one page is joined. Codes, units and accents
are never altered. Only a PDF of two or more pages is cleaned: it is the one format with real
pages, and with one page nothing can be told to repeat. Pure: no I/O, no logging of the text.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from server.memory.document_extract import ExtractedText

__all__ = ["EDGE_ZONE_LINES", "MIN_REPEATS", "CleanedDocument", "clean_document"]

#: How many non-blank lines at the top and at the bottom of a page may be a header or a footer
#: that differs from page to page only by its digits («Página 3 de 120»).
EDGE_ZONE_LINES: Final = 2
#: The fewest pages a line must repeat on to be a running header or footer: on a two- or
#: three-page PDF a real line shared by two pages («Dosis: 500 mg») must not be erased.
MIN_REPEATS: Final = 3
_MIN_PAGES: Final = 2
_PDF: Final = "pdf"
_DIGITS: Final = re.compile(r"\d+")
_DIGITS_MASK: Final = "#"
# A letter on each side of «-\n»; the callback keeps only the lowercase-on-both-sides cases.
_HYPHENATED: Final = re.compile(r"([^\W\d_])-\n([^\W\d_])")


@dataclass(frozen=True)
class CleanedDocument:
    """A document's pages after cleaning.

    Attributes:
        pages: The cleaned text of each page: same count and order as the input.
        dropped_lines: How many header and footer lines were removed.
    """

    pages: tuple[str, ...] = field(repr=False)
    dropped_lines: int = 0


def _mask(line: str) -> str:
    """The line with each run of digits replaced by one placeholder."""
    return _DIGITS.sub(_DIGITS_MASK, line)


def _repeated(counts: Counter[str], page_count: int) -> frozenset[str]:
    """The lines found on more than half of the pages and on at least ``MIN_REPEATS`` of them."""
    return frozenset(
        line for line, pages in counts.items() if pages * 2 > page_count and pages >= MIN_REPEATS
    )


def _join_hyphenated(page: str) -> str:
    """Join «letter-\\nletter» where both letters are lowercase; leave any other hyphen."""

    def join(match: re.Match[str]) -> str:
        before, after = match.group(1), match.group(2)
        if before.islower() and after.islower():
            return before + after
        return match.group(0)

    return _HYPHENATED.sub(join, page)


def _drop_repeated(page: str, exact: frozenset[str], masked: frozenset[str]) -> tuple[str, int]:
    """The page without its repeated lines, and how many were dropped."""
    lines = page.split("\n")
    filled = [i for i, line in enumerate(lines) if line.strip()]
    edge = {*filled[:EDGE_ZONE_LINES], *filled[-EDGE_ZONE_LINES:]}
    drop = {
        i
        for i in filled
        if lines[i].strip() in exact or (i in edge and _mask(lines[i].strip()) in masked)
    }
    if not drop:
        return page, 0
    return "\n".join(line for i, line in enumerate(lines) if i not in drop), len(drop)


def clean_document(text: ExtractedText) -> CleanedDocument:
    """Drop the lines a PDF repeats on its pages and join its hyphenated words.

    A line whose exact text appears on more than half of the pages, and on at least
    ``MIN_REPEATS`` of them, is dropped wherever it sits. A line that repeats that often only
    once its digits are masked is dropped only inside the page's edge zone (its first and last
    ``EDGE_ZONE_LINES`` non-blank lines), so a body line with a number, unit or code of its own
    stays; a short document keeps a line shared by two pages. A word hyphenated across
    two lines of one page is joined when both sides are lowercase letters; never across pages.
    Every other format, and a PDF of one page, is returned unchanged.

    Args:
        text: The extracted text.

    Returns:
        The cleaned pages, as many as *text* has and in the same order (so the OCR confidences
        still pair with them), and the number of lines dropped.
    """
    if text.format != _PDF or len(text.pages) < _MIN_PAGES:
        return CleanedDocument(text.pages)
    stripped = [{line.strip() for line in page.split("\n") if line.strip()} for page in text.pages]
    exact = _repeated(Counter(line for page in stripped for line in page), len(text.pages))
    masked = _repeated(
        Counter(mask for page in stripped for mask in {_mask(line) for line in page}),
        len(text.pages),
    )
    pages: list[str] = []
    dropped = 0
    for page in text.pages:
        kept, count = _drop_repeated(page, exact, masked)
        pages.append(_join_hyphenated(kept))
        dropped += count
    return CleanedDocument(tuple(pages), dropped)
