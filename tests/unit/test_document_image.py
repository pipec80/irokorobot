"""Plan 0091 Task 5 (ADR 0042 decisions 1 and 3): a photograph's text, read in the child."""

from __future__ import annotations

import os
import struct
from typing import TYPE_CHECKING
import zlib

import cv2
import numpy as np
from PIL import Image
import pytest
from server.memory import document_image
from server.memory.document_gate import (
    NO_TEXT_IN_IMAGE,
    TOO_MANY_PIXELS,
    UNREADABLE,
    DocumentRefusedError,
)
from server.memory.document_image import image_pages
from server.vision import ocr_reader

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_CANARY = ["Garantía qqlavaqq", "hasta 2027"]
_SCORES = [0.93, 0.71]
_PAGE = ("\n".join(_CANARY), min(_SCORES))
_PIXEL_CAP = 40_000_000


@pytest.fixture(autouse=True)
def _restore_process_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader sets process-wide limits (it runs in a child); monkeypatch restores them."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", Image.MAX_IMAGE_PIXELS)
    monkeypatch.delenv("OPENCV_IO_MAX_IMAGE_PIXELS", raising=False)


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[np.ndarray]:
    """A fake engine: every frame it is given is kept, and it reads the canary lines, scored."""
    frames: list[np.ndarray] = []

    def fake(frame: np.ndarray) -> list[tuple[str, float]]:
        frames.append(frame)
        return list(zip(_CANARY, _SCORES, strict=True))

    monkeypatch.setattr(ocr_reader, "_read_scored_lines", fake)
    return frames


def _png(path: Path, shape: tuple[int, int] = (60, 120)) -> Path:
    ok, encoded = cv2.imencode(".png", np.full((*shape, 3), 200, dtype=np.uint8))
    assert ok
    path.write_bytes(bytes(encoded))
    return path


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _header_only_png(path: Path, width: int, height: int) -> Path:
    """A PNG whose header declares *width* x *height* and holds no pixels at all."""
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(b""))
        + _chunk(b"IEND", b"")
    )
    return path


def test_a_canary_photo_gives_the_engine_lines_as_one_page(
    tmp_path: Path, seen: list[np.ndarray]
) -> None:
    pages = image_pages(_png(tmp_path / "card.png"))

    # One page: its text and the lowest line score the OCR gave (Plan 0092 Task 7).
    assert pages == (_PAGE,)
    (frame,) = seen
    assert frame.shape == (60, 120, 3)  # colour, as decoded


def test_the_pixel_limits_are_set_before_the_decoder_loads(
    tmp_path: Path, seen: list[np.ndarray]
) -> None:
    image_pages(_png(tmp_path / "card.png"))

    assert os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"] == str(_PIXEL_CAP)
    assert Image.MAX_IMAGE_PIXELS == _PIXEL_CAP


def test_an_image_over_40_megapixels_is_refused_before_it_is_decoded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: list[np.ndarray]
) -> None:
    def decode_was_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the image was decoded")

    monkeypatch.setattr(cv2, "imdecode", decode_was_called)
    # 8000 x 6000 is 48 megapixels: over the cap, under Pillow's own hard error.
    with pytest.raises(DocumentRefusedError) as refused:
        image_pages(_header_only_png(tmp_path / "huge.png", 8000, 6000))

    assert refused.value.reason == TOO_MANY_PIXELS
    assert seen == []


def test_an_image_far_over_the_cap_is_refused_for_its_size_too(tmp_path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as refused:
        image_pages(_header_only_png(tmp_path / "enormous.png", 20000, 20000))

    assert refused.value.reason == TOO_MANY_PIXELS


def test_an_image_at_the_cap_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: list[np.ndarray]
) -> None:
    monkeypatch.setattr(document_image, "_MAX_PIXELS", 60 * 120)

    assert image_pages(_png(tmp_path / "card.png")) == (_PAGE,)


def test_an_undecodable_jpg_is_unreadable(tmp_path: Path, seen: list[np.ndarray]) -> None:
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"\xff\xd8\xff" + b"\x13\x37" * 200)

    with pytest.raises(DocumentRefusedError) as refused:
        image_pages(broken)

    assert refused.value.reason == UNREADABLE
    assert seen == []


def test_an_image_the_decoder_cannot_decode_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: list[np.ndarray]
) -> None:
    monkeypatch.setattr(cv2, "imdecode", lambda *_args, **_kwargs: None)

    with pytest.raises(DocumentRefusedError) as refused:
        image_pages(_png(tmp_path / "card.png"))

    assert refused.value.reason == UNREADABLE


def test_an_image_holding_a_qr_code_is_read_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: list[np.ndarray]
) -> None:
    def detector_was_called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a code detector was called")

    monkeypatch.setattr(cv2, "QRCodeDetector", detector_was_called)
    code = cv2.QRCodeEncoder.create().encode("https://example.test/qqlavaqq")
    assert code is not None
    big = cv2.resize(code, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST)
    ok, encoded = cv2.imencode(".png", big)
    assert ok
    photo = tmp_path / "warranty.png"
    photo.write_bytes(bytes(encoded))

    assert image_pages(photo) == (_PAGE,)
    assert len(seen) == 1


def test_nothing_read_is_no_text_in_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ocr_reader, "_read_scored_lines", lambda _frame: [("  ", 0.9), ("单车", 0.9)]
    )

    with pytest.raises(DocumentRefusedError) as refused:
        image_pages(_png(tmp_path / "blank.png"))

    assert refused.value.reason == NO_TEXT_IN_IMAGE
    assert NO_TEXT_IN_IMAGE == "No encontré texto en esa foto."
