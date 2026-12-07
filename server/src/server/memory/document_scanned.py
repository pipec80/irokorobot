"""A scanned page's text: rendered, then read by the OCR (Plan 0091 Task 6, Plan 0092 Task 5).

A PDF page with no text layer is an image. ``pypdfium2`` renders it (200 DPI, never past 40
megapixels) and the OCR (``server.vision.ocr_reader.ocr_page``) reads it, giving the page's text
and its lowest line score; a blank page is empty text without asking the OCR. Printed characters are all that is read: no code on a page is ever
detected, decoded or followed (ADR 0042 decision 3, ADR 0043 decision 1). ``ScannedPages`` reads
one page at a time, for the PDF read page by page (``document_extract``), and ``scanned_pages``
reads a whole PDF that way. Run only inside the extraction's child process, which reports its
progress after every page so the parent can follow its deadline per page.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Final, Self

from server.memory.document_gate import (
    MAX_PDF_PAGES,
    NO_TEXT,
    TOO_MANY_PAGES,
    UNREADABLE,
    DocumentRefusedError,
    Progress,
)

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

    import numpy as np
    import pypdfium2 as pdfium

    from server.memory.document_extract import ReadPage

__all__ = [
    "MAX_RENDER_PIXELS",
    "MAX_SCANNED_PAGES",
    "RENDER_DPI",
    "ScannedPages",
    "scanned_pages",
]

#: The most pages any PDF may have, typed or scanned (the gate's cap, which the parent enforces).
MAX_SCANNED_PAGES: Final = MAX_PDF_PAGES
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
    """One page as a BGR uint8 frame (pdfium's own layout for an opaque page), at most 40 MP.

    The frame is a view of the bitmap's buffer, never a copy of it (a page near 40 MP is 120 MB).
    The buffer belongs to Python (pypdfium2's native bitmap), not to PDFium, so the frame keeps
    it alive after the page and the document are closed. The view is packed (a row is exactly
    width x 3 bytes) and so contiguous, as the OCR needs. Colour is kept:
    a grayscale render has the same text error rate and a higher peak, because the OCR turns it
    back into three channels (Plan 0092 Task 15).
    """
    width_pt, height_pt = page.get_size()
    if width_pt <= 0 or height_pt <= 0:
        raise DocumentRefusedError(UNREADABLE)
    scale = _scale_for(width_pt, height_pt, dpi)
    # pypdfium2 annotates ``scale`` as int, but takes any float (its own docs: "1 = 72 dpi").
    bitmap = page.render(scale=scale)  # pyright: ignore[reportArgumentType]
    frame: np.ndarray = bitmap.to_numpy()  # pypdfium2 ships no type for the view it builds
    return frame


def _is_blank(frame: np.ndarray) -> bool:
    """Whether every pixel of the frame is the same (an empty page)."""
    return bool(frame.min() == frame.max())


def _ocr(frame: np.ndarray) -> ReadPage:
    """The text the OCR reads in a BGR frame, with its lowest line score (``None``: no line)."""
    from server.vision.ocr_reader import ocr_page  # noqa: PLC0415 - loads the OCR models

    return ocr_page(frame)


class ScannedPages:
    """The pages of one PDF, read one at a time by the OCR; PDFium opens on the first one asked.

    A PDF whose pages all have a text layer never opens PDFium. Use it as a context manager so
    the document is closed.
    """

    def __init__(self, path: Path, dpi: int = RENDER_DPI) -> None:
        """Keep the file and the resolution; nothing is opened yet.

        Args:
            path: A PDF the gate has accepted and whose active content was already refused.
            dpi: The resolution a page is rendered at (lowered for a page past 40 megapixels).
        """
        self._path = path
        self._dpi = dpi
        self._document: pdfium.PdfDocument | None = None

    def __enter__(self) -> Self:
        """Return itself; the document is closed on exit."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Close the document."""
        self.close()

    def _open(self) -> pdfium.PdfDocument:
        import pypdfium2 as pdfium  # noqa: PLC0415 - only the child parses

        if self._document is None:
            try:
                self._document = pdfium.PdfDocument(self._path)
            except pdfium.PdfiumError as exc:
                raise DocumentRefusedError(UNREADABLE) from exc
        return self._document

    def __len__(self) -> int:
        """The PDF's pages, as PDFium counts them.

        Raises:
            DocumentRefusedError: ``UNREADABLE`` when PDFium cannot open the file.
        """
        return len(self._open())

    def read(self, index: int) -> ReadPage:
        """The page at *index* (from zero) read by the OCR: its lines joined by a line break.

        Returns:
            ``(text, confidence)``: the OCR's text and the lowest score among its lines. A blank
            page, which the OCR is never asked to read, is ``("", None)``.

        Raises:
            DocumentRefusedError: ``UNREADABLE`` when PDFium cannot open or render it.
        """
        import pypdfium2 as pdfium  # noqa: PLC0415 - only the child parses

        document = self._open()
        try:
            page = document[index]
            try:
                frame = _render_page(page, self._dpi)
            finally:
                page.close()
        except pdfium.PdfiumError as exc:
            raise DocumentRefusedError(UNREADABLE) from exc
        return ("", None) if _is_blank(frame) else _ocr(frame)

    def close(self) -> None:
        """Close the document, if it was opened."""
        if self._document is not None:
            self._document.close()
            self._document = None


def scanned_pages(
    path: Path,
    *,
    max_pages: int = MAX_SCANNED_PAGES,
    dpi: int = RENDER_DPI,
    progress: Progress,
) -> tuple[str, ...]:
    """The text of each page of a PDF, every page read by the OCR.

    Args:
        path: A PDF the gate has accepted and whose active content was already refused.
        max_pages: The most pages read; a longer PDF is refused before any is rendered.
        dpi: The resolution a page is rendered at (lowered for a page past 40 megapixels).
        progress: Told ``(0, total)`` before the first page is rendered, then ``(i, total)`` after
            each page.

    Returns:
        One text per page (empty for a blank page); lines are joined by a line break.

    Raises:
        DocumentRefusedError: ``TOO_MANY_PAGES``, ``UNREADABLE`` when pdfium cannot open
            or render it, or ``NO_TEXT`` when no page holds any text.
    """
    with ScannedPages(path, dpi) as pages:
        total = len(pages)
        if total > max_pages:
            raise DocumentRefusedError(TOO_MANY_PAGES)
        progress(0, total)
        texts: list[str] = []
        for index in range(total):
            texts.append(pages.read(index)[0])
            progress(index + 1, total)
    if not any(texts):
        raise DocumentRefusedError(NO_TEXT)
    return tuple(texts)
