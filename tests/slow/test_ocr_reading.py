"""Plan 0090 Task 3: the real OCR reads a canary card drawn in memory (slow: loads its models)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np
import pytest
from server.memory.document_extract import extract_text
from server.memory.document_image import image_pages
from server.memory.document_sections import SECTION_MAX_CHARS, cut_sections
from server.vision import ocr_reader

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.slow, pytest.mark.process]

_LINES = ("BOLETA QQLUZQQ", "TOTAL A PAGAR 12345")
# Measured with the default RapidOCR models (2026-12-01) on the card below: 0.994 sharp, 0.563
# at this sigma (the line is garbled but still read). The engine is not monotonic in the blur
# (sigma 3.0 and 4.0 read it at 0.998), so this value is chosen, not interpolated.
_BLUR_SIGMA = 3.5


def _card() -> bytes:
    canvas = np.full((480, 640, 3), 255, dtype=np.uint8)
    for index, line in enumerate(_LINES):
        cv2.putText(
            canvas, line, (30, 120 + index * 90), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (0, 0, 0), 3
        )
    ok, encoded = cv2.imencode(".jpg", canvas)
    assert ok
    return bytes(encoded)


def test_the_real_ocr_reads_a_photographed_card_through_image_pages(tmp_path: Path) -> None:
    pytest.importorskip("rapidocr")
    canvas = np.full((300, 1100, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas,
        "Garantia qqlavaqq hasta 2027",
        (30, 160),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.6,
        (0, 0, 0),
        4,
    )
    card = tmp_path / "warranty.png"
    assert cv2.imwrite(str(card), canvas)

    ((page, confidence),) = image_pages(card)

    assert "qqlavaqq" in page.lower()
    assert confidence is not None
    assert 0.0 <= confidence <= 1.0


def _stored_confidence(photo: Path) -> float:
    """What a section of the photograph would store: read in the child, then cut."""
    sections = cut_sections(extract_text(photo), max_chars=SECTION_MAX_CHARS)
    confidences = [s.ocr_confidence for s in sections if s.ocr_confidence is not None]
    assert confidences, "the OCR read nothing"
    return min(confidences)


def test_a_blurred_page_stores_a_lower_confidence_than_a_sharp_one(tmp_path: Path) -> None:
    """Plan 0092 Task 7: the OCR's own score travels from the child to the stored section."""
    pytest.importorskip("rapidocr")
    sharp = np.full((300, 1100, 3), 255, dtype=np.uint8)
    cv2.putText(
        sharp, "Garantia qqlavaqq hasta 2027", (30, 160), cv2.FONT_HERSHEY_SIMPLEX, 1.6, 0, 4
    )
    blurred = cv2.GaussianBlur(sharp, (0, 0), sigmaX=_BLUR_SIGMA)
    sharp_png, blurred_png = tmp_path / "nitida.png", tmp_path / "borrosa.png"
    assert cv2.imwrite(str(sharp_png), sharp)
    assert cv2.imwrite(str(blurred_png), blurred)

    assert _stored_confidence(blurred_png) < _stored_confidence(sharp_png)


async def test_the_real_ocr_reads_a_canary_card() -> None:
    pytest.importorskip("rapidocr")
    text = await ocr_reader.ocr_read_text(_card())
    folded = " ".join(text.upper().split())
    assert "QQLUZQQ" in folded
    assert "12345" in folded
