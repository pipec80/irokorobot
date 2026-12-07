"""Plan 0091 Task 6: the real OCR reads a two-page scanned PDF (slow: loads its models).

The PDF is image-only (no text layer), built with Pillow from two canary cards, and read through
``extract_text``: its child process renders each page with pypdfium2 and reads it with the OCR.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np
from PIL import Image
import pytest
from server.memory import document_extract
from server.memory.document_extract import extract_text

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.slow

_PAGES = (
    ("ZZCANARYZZ GARANTIA", "FACTURA 12345"),
    ("QQLAVAQQ SEGUNDA HOJA", "TOTAL 67890"),
)


def _card(lines: tuple[str, ...]) -> Image.Image:
    canvas = np.full((800, 1100, 3), 255, dtype=np.uint8)
    for index, line in enumerate(lines):
        cv2.putText(
            canvas, line, (40, 200 + index * 160), cv2.FONT_HERSHEY_SIMPLEX, 2.2, (0, 0, 0), 5
        )
    return Image.fromarray(canvas)


def _scanned_pdf(path: Path) -> Path:
    first, *rest = (_card(lines) for lines in _PAGES)
    first.save(path, "PDF", save_all=True, append_images=rest, resolution=150.0)
    return path


def test_the_real_ocr_reads_both_pages_of_a_scanned_pdf(tmp_path: Path) -> None:
    pytest.importorskip("rapidocr")
    told: list[tuple[int, int]] = []

    extracted = extract_text(
        _scanned_pdf(tmp_path / "escaneado.pdf"),
        progress=lambda done, total: told.append((done, total)),
    )

    assert extracted.format == "pdf"
    assert len(extracted.pages) == len(_PAGES)
    first, second = (" ".join(page.upper().split()) for page in extracted.pages)
    assert "ZZCANARYZZ" in first
    assert "12345" in first
    assert "QQLAVAQQ" in second
    assert "67890" in second
    assert len(extracted.confidences) == len(_PAGES)
    assert all(c is not None and 0.0 <= c <= 1.0 for c in extracted.confidences)
    assert told[0] == (0, 2)
    assert told[-1] == (2, 2)


def test_a_photograph_near_the_pixel_cap_is_read_under_the_default_memory_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0092 Task 15 fix: the image child is capped too, and the worst photo (39.7 MP) fits."""
    pytest.importorskip("rapidocr")
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 300.0)  # an image has a total limit
    canvas = np.full((6300, 6300, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas, "ZZCANARIO PAGINA", (200, 600), cv2.FONT_HERSHEY_SIMPLEX, 6.0, (0, 0, 0), 12
    )
    path = tmp_path / "enorme.jpg"
    assert cv2.imwrite(str(path), canvas)

    extracted = extract_text(path)

    assert "ZZCANARIO" in " ".join(extracted.pages[0].upper().split())


def test_a_normal_a4_scan_is_read_under_the_default_memory_cap(tmp_path: Path) -> None:
    """Plan 0092 Task 15: one A4 page at the production 200 DPI peaks near 710 MB, the cap 1500."""
    pytest.importorskip("rapidocr")
    canvas = np.full((2339, 1654, 3), 255, dtype=np.uint8)  # A4 at 200 DPI
    cv2.putText(
        canvas, "ZZCANARYZZ GARANTIA", (80, 400), cv2.FONT_HERSHEY_SIMPLEX, 2.4, (0, 0, 0), 5
    )
    path = tmp_path / "a4.pdf"
    Image.fromarray(canvas).save(path, "PDF", resolution=200.0)

    extracted = extract_text(path)

    assert "ZZCANARYZZ" in " ".join(extracted.pages[0].upper().split())
