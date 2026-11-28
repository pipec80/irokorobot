"""A scanned PDF's text: each page rendered, then read by the OCR (Plan 0091 Task 6, ADR 0042).

A PDF with no text layer is a stack of page images. ``pypdfium2`` renders each page (200 DPI,
never past 40 megapixels) and the OCR (``server.vision.ocr_reader.ocr_lines``) reads it; a blank
page is empty text without asking the OCR. Printed characters are all that is read: no code on a
scanned page is ever detected, decoded or followed (ADR 0042 decision 3). Run only inside the
extraction's child process, which reports its progress so the parent can extend its time limit.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Final

import numpy as np

from server.memory.document_gate import (
    NO_TEXT,
    TOO_MANY_SCANNED_PAGES,
    UNREADABLE,
    DocumentRefusedError,
    Progress,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pypdfium2 as pdfium

__all__ = ["MAX_RENDER_PIXELS", "MAX_SCANNED_PAGES", "RENDER_DPI", "scanned_pages"]

#: The most pages a scanned PDF may have.
MAX_SCANNED_PAGES: Final = 1000
#: The resolution a page is rendered at.
RENDER_DPI: Final = 200
#: The most pixels one rendered page may have (the same bound as a photograph).
MAX_RENDER_PIXELS: Final = 40_000_000
_POINTS_PER_INCH: Final = 72
# The renderer rounds a page's size up to whole pixels; a page that had to be shrunk to fit is
# shrunk a little more so the rounding never takes it past the bound.
_FIT_MARGIN: Final = 0.999


def _scale_for(width_pt: float, height_pt: float, dpi: int) -> float:
    """The render scale for a page of the given size in points: *dpi*, lowered to fit the bound."""
    scale = dpi / _POINTS_PER_INCH
    pixels = width_pt * scale * height_pt * scale
    if pixels > MAX_RENDER_PIXELS:
        scale *= math.sqrt(MAX_RENDER_PIXELS / pixels) * _FIT_MARGIN
    return scale


def _render_page(page: pdfium.PdfPage, dpi: int) -> np.ndarray:
    """One page as a BGR uint8 frame (pdfium's own layout for an opaque page), at most 40 MP."""
    width_pt, height_pt = page.get_size()
    if width_pt <= 0 or height_pt <= 0:
        raise DocumentRefusedError(UNREADABLE)
    scale = _scale_for(width_pt, height_pt, dpi)
    # pypdfium2 annotates ``scale`` as int, but takes any float (its own docs: "1 = 72 dpi").
    bitmap = page.render(scale=scale)  # pyright: ignore[reportArgumentType]
    # A copy: the frame must outlive the bitmap and be contiguous for the OCR.
    return np.array(bitmap.to_numpy())


def _is_blank(frame: np.ndarray) -> bool:
    """Whether every pixel of the frame is the same (an empty page)."""
    return bool(frame.min() == frame.max())


def _ocr(frame: np.ndarray) -> list[str]:
    """The lines of text the OCR reads in a BGR frame."""
    from server.vision.ocr_reader import ocr_lines  # noqa: PLC0415 - loads the OCR models

    return ocr_lines(frame)


def _read_pages(
    document: pdfium.PdfDocument, max_pages: int, dpi: int, progress: Progress
) -> list[str]:
    total = len(document)
    if total > max_pages:
        raise DocumentRefusedError(TOO_MANY_SCANNED_PAGES)
    progress(0, total)
    texts: list[str] = []
    for index in range(total):
        page = document[index]
        try:
            frame = _render_page(page, dpi)
        finally:
            page.close()
        texts.append("" if _is_blank(frame) else "\n".join(_ocr(frame)))
        progress(index + 1, total)
    return texts


def scanned_pages(
    path: Path,
    *,
    max_pages: int = MAX_SCANNED_PAGES,
    dpi: int = RENDER_DPI,
    progress: Progress,
) -> tuple[str, ...]:
    """The text of each page of a scanned PDF, read by the OCR.

    Args:
        path: A PDF the gate has accepted and whose active content was already refused.
        max_pages: The most pages read; a longer PDF is refused before any is rendered.
        dpi: The resolution a page is rendered at (lowered for a page past 40 megapixels).
        progress: Told ``(0, total)`` before the first page is rendered, then ``(i, total)`` after
            each page.

    Returns:
        One text per page (empty for a blank page); lines are joined by a line break.

    Raises:
        DocumentRefusedError: ``TOO_MANY_SCANNED_PAGES``, ``UNREADABLE`` when pdfium cannot open
            or render it, or ``NO_TEXT`` when no page holds any text.
    """
    import pypdfium2 as pdfium  # noqa: PLC0415 - only the child parses

    try:
        document = pdfium.PdfDocument(path)
        try:
            texts = _read_pages(document, max_pages, dpi, progress)
        finally:
            document.close()
    except pdfium.PdfiumError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not any(texts):
        raise DocumentRefusedError(NO_TEXT)
    return tuple(texts)
