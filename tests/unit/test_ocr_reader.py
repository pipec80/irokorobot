"""Plan 0090 Task 3 (ADR 0041 decision 1): the OCR reader behind the reading seam."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging

import cv2
import httpx
import numpy as np
from pydantic import ValidationError
import pytest
from server.exceptions import VisionError
from server.settings import Settings, settings
from server.vision import ocr_reader
from server.vision.read_text import read_text

pytestmark = pytest.mark.unit

_CANARY = ["Boleta qqluzqq", "Total a pagar: $12.345", "Vence: 15-12-2026"]


@dataclass
class _Result:
    txts: tuple[str, ...] | None
    scores: tuple[float, ...] | None = None


@dataclass
class _FakeEngine:
    lines: list[str]
    scores: list[float] | None = None
    seen: list[np.ndarray] = field(default_factory=list)
    error: Exception | None = None

    def __call__(self, image: np.ndarray) -> _Result:
        self.seen.append(image)
        if self.error is not None:
            raise self.error
        scores = None if self.scores is None else tuple(self.scores)
        return _Result(txts=tuple(self.lines), scores=scores)


def _jpeg() -> bytes:
    ok, encoded = cv2.imencode(".jpg", np.full((48, 96, 3), 180, dtype=np.uint8))
    assert ok
    return bytes(encoded)


def _no_ollama() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the vision model was called: {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _FakeEngine:
    fake = _FakeEngine(lines=list(_CANARY))
    monkeypatch.setattr(settings, "reading_engine", "rapidocr")
    monkeypatch.setattr(ocr_reader, "_load_engine", lambda: fake)
    monkeypatch.setattr(ocr_reader, "_engine", None)
    return fake


def test_the_reader_is_rapidocr_by_default_and_vlm_remains() -> None:
    assert Settings.model_fields["reading_engine"].default == "rapidocr"
    Settings(reading_engine="vlm")
    with pytest.raises(ValidationError):
        Settings(reading_engine="tesseract")  # type: ignore[arg-type]  # the refused value is the test


async def test_the_ocr_reads_the_frame_and_never_calls_the_vision_model(
    engine: _FakeEngine,
) -> None:
    async with _no_ollama() as client:
        text = await read_text(client, _jpeg())

    assert text == "\n".join(_CANARY)
    (image,) = engine.seen
    # Decision 9 as amended: the frame as taken, in colour; a contrast step misread a real figure.
    assert image.shape == (48, 96, 3)
    assert int(image.min()) >= 170


async def test_an_engine_failure_is_a_vision_error_not_a_fallback(engine: _FakeEngine) -> None:
    engine.error = RuntimeError("model broken")
    async with _no_ollama() as client:
        with pytest.raises(VisionError):
            await read_text(client, _jpeg())


@pytest.mark.parametrize("lines", [[], ["   "], ["单车"]])
async def test_nothing_readable_is_a_vision_error(engine: _FakeEngine, lines: list[str]) -> None:
    engine.lines = lines
    async with _no_ollama() as client:
        with pytest.raises(VisionError):
            await read_text(client, _jpeg())


async def test_characters_of_another_script_are_dropped(engine: _FakeEngine) -> None:
    engine.lines = ["CANARIO单车", "PAN, TÉ, FÓSFOROS"]
    async with _no_ollama() as client:
        assert await read_text(client, _jpeg()) == "CANARIO\nPAN, TÉ, FÓSFOROS"


async def test_an_undecodable_frame_is_a_vision_error(engine: _FakeEngine) -> None:
    async with _no_ollama() as client:
        with pytest.raises(VisionError):
            await read_text(client, b"not an image")
    assert engine.seen == []


def test_ocr_lines_is_the_public_sync_reading_with_each_line_cleaned(
    engine: _FakeEngine,
) -> None:
    engine.lines = ["CANARIO单车", "  ", "PAN,   TÉ", "单车", "  FÓSFOROS  "]

    frame = np.full((48, 96, 3), 180, dtype=np.uint8)
    assert ocr_reader.ocr_lines(frame) == ["CANARIO", "PAN, TÉ", "FÓSFOROS"]
    assert engine.seen == [frame]
    assert "ocr_lines" in ocr_reader.__all__


def test_ocr_lines_of_a_blank_frame_is_empty(engine: _FakeEngine) -> None:
    engine.lines = []

    assert ocr_reader.ocr_lines(np.zeros((8, 8, 3), dtype=np.uint8)) == []


def test_scored_lines_keep_each_line_s_score_with_the_same_cleaning(engine: _FakeEngine) -> None:
    """Plan 0092 Task 7: the score of a dropped line goes with it."""
    engine.lines = ["CANARIO单车", "  ", "PAN,   TÉ", "单车", "  FÓSFOROS  "]
    engine.scores = [0.91, 0.99, 0.85, 0.7, 0.6]

    frame = np.full((48, 96, 3), 180, dtype=np.uint8)
    scored = ocr_reader.ocr_scored_lines(frame)

    assert scored == [("CANARIO", 0.91), ("PAN, TÉ", 0.85), ("FÓSFOROS", 0.6)]
    assert [text for text, _score in scored] == ocr_reader.ocr_lines(frame)
    assert "ocr_scored_lines" in ocr_reader.__all__


@pytest.mark.parametrize(
    "raw, kept",
    [(1.7, 1.0), (-0.2, 0.0), (float("nan"), 0.0), (0.5, 0.5)],
)
def test_a_score_outside_zero_to_one_is_held_to_the_range(
    engine: _FakeEngine, raw: float, kept: float
) -> None:
    engine.lines = ["CANARIO"]
    engine.scores = [raw]

    assert ocr_reader.ocr_scored_lines(np.zeros((8, 8, 3), dtype=np.uint8)) == [("CANARIO", kept)]


def test_a_page_is_its_lines_and_the_lowest_score_among_them(engine: _FakeEngine) -> None:
    engine.lines = ["Boleta qqluzqq", "Total", "12.345"]
    engine.scores = [0.97, 0.62, 0.88]

    text, confidence = ocr_reader.ocr_page(np.zeros((8, 8, 3), dtype=np.uint8))

    assert text == "Boleta qqluzqq\nTotal\n12.345"
    assert confidence == 0.62
    assert "ocr_page" in ocr_reader.__all__


def test_a_page_with_no_line_has_no_confidence(engine: _FakeEngine) -> None:
    engine.lines = ["单车"]
    engine.scores = [0.9]

    assert ocr_reader.ocr_page(np.zeros((8, 8, 3), dtype=np.uint8)) == ("", None)


async def test_a_reading_logs_counts_never_the_text(
    engine: _FakeEngine, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with _no_ollama() as client:
        await read_text(client, _jpeg())
    engine.error = RuntimeError("qqluzqq")
    async with _no_ollama() as client:
        with pytest.raises(VisionError):
            await read_text(client, _jpeg())

    assert "qqluzqq" not in caplog.text
    assert "12.345" not in caplog.text
    assert any(getattr(r, "event", None) == "vision.ocr_read" for r in caplog.records)
