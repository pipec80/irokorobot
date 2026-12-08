"""A photograph's text, read in the child process (Plan 0091 Task 5, ADR 0042 decisions 1 and 3).

``image_pages`` runs only inside ``document_extract``'s child. It reads the image's size from its
header first (Pillow, nothing decoded) and refuses one over 40 megapixels; then OpenCV decodes
it (honouring a phone photo's EXIF orientation) and the OCR reads it, as the camera reading does.
A QR code or a barcode in the photo is just ink: no code is detected, decoded or used to refuse
(ADR 0042 decision 3). Nothing here logs the text read.

Image contract: JPEG/PNG · at most 40 megapixels · ONE page of text per image.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Final
import warnings

from server.memory.document_gate import (
    NO_TEXT_IN_IMAGE,
    TOO_MANY_PIXELS,
    UNREADABLE,
    DocumentRefusedError,
)

if TYPE_CHECKING:
    from pathlib import Path

    from server.memory.document_extract import ReadPage

__all__ = ["image_pages"]

#: The most pixels (width x height) an image may declare; the same cap for Pillow and OpenCV.
_MAX_PIXELS: Final = 40_000_000
_OPENCV_LIMIT_ENV: Final = "OPENCV_IO_MAX_IMAGE_PIXELS"


def _check_size(path: Path) -> None:
    """Refuse an image over the pixel cap from its header alone, decoding nothing.

    Pillow's own bomb check (a warning past the cap, an error past twice the cap) runs when the
    header is opened; both are turned into the same refusal, since both mean too many pixels.
    """
    from PIL import Image  # noqa: PLC0415 - only the child parses a file

    Image.MAX_IMAGE_PIXELS = _MAX_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                width, height = image.size
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise DocumentRefusedError(TOO_MANY_PIXELS) from exc
    except (OSError, SyntaxError, ValueError) as exc:  # includes UnidentifiedImageError
        raise DocumentRefusedError(UNREADABLE) from exc
    if width * height > _MAX_PIXELS:
        raise DocumentRefusedError(TOO_MANY_PIXELS)


def image_pages(path: Path) -> tuple[ReadPage, ...]:
    """The text the OCR reads in the photograph at *path*, as a single page.

    Args:
        path: A JPEG or PNG the gate already accepted (size, magic bytes).

    Returns:
        One page, ``(text, confidence)``: the lines read, in reading order, joined by newlines,
        and the lowest score the OCR gave among them.

    Raises:
        DocumentRefusedError: ``TOO_MANY_PIXELS`` over 40 megapixels (refused before decoding),
            ``UNREADABLE`` when the image cannot be opened or decoded, ``NO_TEXT_IN_IMAGE`` when
            the OCR reads nothing.
    """
    # OpenCV reads this variable when it loads, so it is set before the first cv2 import.
    os.environ[_OPENCV_LIMIT_ENV] = str(_MAX_PIXELS)
    _check_size(path)
    import cv2  # noqa: PLC0415 - heavy, and must follow the environment limit above
    import numpy as np  # noqa: PLC0415 - heavy, only the child parses a file

    from server.vision.ocr_reader import ocr_page  # noqa: PLC0415 - imports cv2 and numpy

    try:
        data = path.read_bytes()
        frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    except (OSError, cv2.error) as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if frame is None:
        raise DocumentRefusedError(UNREADABLE)
    text, confidence = ocr_page(frame)
    if not text:
        raise DocumentRefusedError(NO_TEXT_IN_IMAGE)
    return ((text, confidence),)
