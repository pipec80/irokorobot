"""Plan 0090 Task 3: the real OCR reads a canary card drawn in memory (slow: loads its models)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import cv2
import numpy as np
import pytest
from server.memory.document_image import image_pages
from server.vision import ocr_reader

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.slow

_LINES = ("BOLETA QQLUZQQ", "TOTAL A PAGAR 12345")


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

    (page,) = image_pages(card)

    assert "qqlavaqq" in page.lower()


async def test_the_real_ocr_reads_a_canary_card() -> None:
    pytest.importorskip("rapidocr")
    text = await ocr_reader.ocr_read_text(_card())
    folded = " ".join(text.upper().split())
    assert "QQLUZQQ" in folded
    assert "12345" in folded
