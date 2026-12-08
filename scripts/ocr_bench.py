"""The synthetic camera bench of Plan 0092 (ADR 0043 decision 6): the OCR's character error rate.

Draws invented Spanish canary cards in memory (Pillow's default font only; nothing is written to
disk), degrades them in seven variants a camera produces, reads each frame with today's camera
OCR (``server.vision.ocr_reader.ocr_lines``, RapidOCR on the CPU) and writes the character error
rate (CER) per variant. The clean card is the reference.

Variants: ``clean``, ``rotation_plus10``, ``rotation_minus10`` (+-10 degrees), ``blur`` (Gaussian),
``jpeg_q40`` (JPEG quality 40), ``low_contrast``, ``small_text`` (14-pixel text) and ``moire`` (the
interference bands of a phone screen). Every variant is deterministic (seeded).

CER is the Levenshtein edit distance between the reference and the OCR's text over the reference
length, computed on the normalized text: whitespace collapsed to single spaces, case and accents
kept (a lost accent is a real error). A variant's value is the total edit distance over all cards
divided by their total reference length. Pillow's default font has no accented glyphs, so the cards
draw ASCII only; the normalization still keeps accents for the day a card carries them.

``RECORDED_CER`` holds the values measured on today's code. The script exits non-zero and names
every variant whose CER exceeds its recorded value plus ``TOLERANCE``. Nothing here logs the cards'
text; only rates. No Ollama and no Whisper: RapidOCR alone, a few seconds on the CPU.

Usage:
    uv run python scripts/ocr_bench.py
    uv run python scripts/ocr_bench.py --out ocr-bench.json
"""

from __future__ import annotations

from pathlib import Path
import sys

# Direct execution puts scripts/ on sys.path[0]; the ``server`` package is found through the
# workspace environment, and the repo root keeps ``scripts.*`` imports working as under pytest.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # after the sys.path bootstrap, by design
import json
import logging
import random
from typing import TYPE_CHECKING, Final

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

logger = logging.getLogger(__name__)

__all__ = [
    "CARDS",
    "CLEAN_VARIANT",
    "RECORDED_CER",
    "TOLERANCE",
    "VARIANTS",
    "character_error_rate",
    "find_regressions",
    "main",
    "render_variant",
    "run_bench",
]

type Reader = Callable[[np.ndarray], list[str]]

# Invented canaries: a pharmacy label, a bill and a short instruction with a negation. ASCII only
# (Pillow's default font draws no accented glyphs).
CARDS: Final[tuple[tuple[str, ...], ...]] = (
    ("Clinica Canario", "Receta de Canario Uno", "Tomar una pastilla cada 8 horas"),
    ("Boleta Canario", "Total a pagar: $12.345", "Vence el 15 de enero"),
    ("Aviso Canario", "No tomar con alcohol", "No usar si la caja esta abierta"),
)

CLEAN_VARIANT: Final = "clean"
VARIANTS: Final[tuple[str, ...]] = (
    CLEAN_VARIANT,
    "rotation_plus10",
    "rotation_minus10",
    "blur",
    "jpeg_q40",
    "low_contrast",
    "small_text",
    "moire",
)

# CER measured on today's code (Plan 0092 Task 3); a run fails when a variant exceeds its value
# plus TOLERANCE.
RECORDED_CER: Final[dict[str, float]] = {
    "clean": 0.0,
    "rotation_plus10": 0.0,
    "rotation_minus10": 0.0,
    "blur": 0.0,
    "jpeg_q40": 0.0,
    "low_contrast": 0.0,
    "small_text": 0.0,
    "moire": 0.0415,
}
TOLERANCE: Final = 0.02

_SEED: Final = 92
_CANVAS_SIZE: Final = (960, 360)  # width, height: within the camera route's 1280x720 frame
_MARGIN: Final = 40
_TEXT_PX: Final = 36
_SMALL_TEXT_PX: Final = 14
_WHITE: Final = (255, 255, 255)
_BLACK: Final = (0, 0, 0)
_ROTATION_DEGREES: Final = 10.0
_BLUR_SIGMA: Final = 4.0  # on 36-pixel text; the reader's cliff sits between 4 and 5
_JPEG_QUALITY: Final = 40
_CONTRAST_KEEP: Final = 0.1  # share of the ink's darkness left in the low-contrast variant
_MOIRE_PERIODS: Final = (3.1, 3.4)  # pixels; two close gratings beat into slow bands
_MOIRE_ANGLES: Final = (0.0, 0.35)  # radians
_MOIRE_DEPTH: Final = 0.5  # how much of the card's brightness the gratings can remove


def _normalize(text: str) -> str:
    """Collapse every run of whitespace to one space; case and accents stay."""
    return " ".join(text.split())


def _edit_distance(left: str, right: str) -> int:
    """Levenshtein distance between *left* and *right* (insert, delete, substitute: cost 1)."""
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, start=1):
        current = [row]
        for column, right_char in enumerate(right, start=1):
            substitution = previous[column - 1] + (left_char != right_char)
            current.append(min(previous[column] + 1, current[column - 1] + 1, substitution))
        previous = current
    return previous[-1]


def character_error_rate(reference: str, hypothesis: str) -> float:
    """Return the edit distance over the reference length, on the normalized texts.

    Args:
        reference: The text drawn on the card.
        hypothesis: The text the OCR read.

    Returns:
        The CER; 0.0 for an exact reading, 1.0 or more when nothing useful was read.
    """
    expected = _normalize(reference)
    if not expected:
        raise ValueError("the reference text is empty")
    return _edit_distance(expected, _normalize(hypothesis)) / len(expected)


def _draw_card(lines: Sequence[str], text_px: int) -> Image.Image:
    """Draw *lines* in black on a white canvas with the default font at *text_px* pixels."""
    image = Image.new("RGB", _CANVAS_SIZE, _WHITE)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=text_px)
    step = round(text_px * 1.9)
    for index, line in enumerate(lines):
        draw.text((_MARGIN, _MARGIN + index * step), line, font=font, fill=_BLACK)
    return image


def _to_bgr(image: Image.Image) -> np.ndarray:
    """The BGR uint8 frame ``ocr_lines`` reads."""
    return cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)


def _rotated(image: Image.Image, degrees: float) -> np.ndarray:
    """Rotate on a white background, keeping the whole card in frame."""
    turned = image.rotate(degrees, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=_WHITE)
    return _to_bgr(turned)


def _jpeg(frame: np.ndarray) -> np.ndarray:
    """Round-trip *frame* through JPEG at quality 40."""
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
    if not ok:
        raise RuntimeError("the JPEG encoder failed")
    return cv2.imdecode(encoded, cv2.IMREAD_COLOR)


def _low_contrast(frame: np.ndarray) -> np.ndarray:
    """Keep a tenth of the ink's darkness: pale gray text on white."""
    faded = 255.0 - (255.0 - frame.astype(np.float32)) * _CONTRAST_KEEP
    return faded.astype(np.uint8)


def _moire(frame: np.ndarray) -> np.ndarray:
    """Multiply the card by two close sinusoidal gratings, as a phone screen photographed does."""
    rng = random.Random(_SEED)  # noqa: S311 - a seeded phase, not security
    height, width = frame.shape[:2]
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    shade = np.ones((height, width), dtype=np.float32)
    for period, angle in zip(_MOIRE_PERIODS, _MOIRE_ANGLES, strict=True):
        phase = rng.uniform(0.0, 2 * np.pi)
        wave = np.cos(2 * np.pi * (xs * np.cos(angle) + ys * np.sin(angle)) / period + phase)
        shade -= _MOIRE_DEPTH / len(_MOIRE_PERIODS) * (0.5 + 0.5 * wave)
    return np.clip(frame.astype(np.float32) * shade[..., None], 0, 255).astype(np.uint8)


def render_variant(lines: Sequence[str], variant: str) -> np.ndarray:
    """Draw a card and degrade it as *variant* says.

    Args:
        lines: The card's text lines.
        variant: One of ``VARIANTS``.

    Returns:
        A BGR uint8 frame, deterministic for the same arguments.

    Raises:
        ValueError: If *variant* is unknown.
    """
    card = _draw_card(lines, _SMALL_TEXT_PX if variant == "small_text" else _TEXT_PX)
    match variant:
        case "clean" | "small_text":
            frame = _to_bgr(card)
        case "rotation_plus10":
            frame = _rotated(card, _ROTATION_DEGREES)
        case "rotation_minus10":
            frame = _rotated(card, -_ROTATION_DEGREES)
        case "blur":
            frame = cv2.GaussianBlur(_to_bgr(card), (0, 0), _BLUR_SIGMA)
        case "jpeg_q40":
            frame = _jpeg(_to_bgr(card))
        case "low_contrast":
            frame = _low_contrast(_to_bgr(card))
        case "moire":
            frame = _moire(_to_bgr(card))
        case _:
            raise ValueError(f"unknown variant: {variant}")
    return frame


def run_bench(reader: Reader) -> dict[str, float]:
    """Read every card in every variant with *reader* and return the CER per variant.

    Args:
        reader: ``ocr_lines``-shaped callable: a BGR frame in, the text lines out.

    Returns:
        The variant's total edit distance over its total reference length, keyed by variant.
    """
    rates: dict[str, float] = {}
    for variant in VARIANTS:
        edits = 0
        length = 0
        for lines in CARDS:
            expected = _normalize(" ".join(lines))
            read = " ".join(reader(render_variant(lines, variant)))
            edits += round(character_error_rate(expected, read) * len(expected))
            length += len(expected)
        rates[variant] = edits / length
    return rates


def find_regressions(
    measured: dict[str, float],
    recorded: dict[str, float] = RECORDED_CER,
    tolerance: float = TOLERANCE,
) -> list[str]:
    """Return the variants whose CER exceeds the recorded value plus *tolerance*.

    Args:
        measured: The run's CER per variant.
        recorded: The CER recorded on the reference code.
        tolerance: The slack allowed above the recorded value.

    Returns:
        The names of the variants that regressed, in the order of *recorded*.
    """
    return [
        variant
        for variant, value in recorded.items()
        if measured.get(variant, float("inf")) > value + tolerance
    ]


def _default_reader() -> Reader:
    """Today's camera OCR; imported on demand because its engine is heavy."""
    from server.vision.ocr_reader import ocr_lines  # noqa: PLC0415 - heavy, only for a real run

    return ocr_lines


def main(argv: Sequence[str] | None = None, reader: Reader | None = None) -> int:
    """Run the bench; exit code 1 (naming the variants) when any variant regressed.

    Args:
        argv: Command-line arguments; the process' own when ``None``.
        reader: The OCR to measure; today's camera OCR when ``None``.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="Synthetic camera OCR bench (Plan 0092).")
    parser.add_argument("--out", type=Path, default=None, help="write the per-variant CER as JSON")
    args = parser.parse_args(argv)

    measured = run_bench(reader if reader is not None else _default_reader())
    regressions = find_regressions(measured)
    for variant in VARIANTS:
        logger.info(
            "%-17s CER %.4f (recorded %.4f)", variant, measured[variant], RECORDED_CER[variant]
        )
    if args.out is not None:
        report = {
            "cer": measured,
            "recorded": RECORDED_CER,
            "tolerance": TOLERANCE,
            "regressions": regressions,
        }
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if regressions:
        logger.error("OCR bench regressed on: %s", ", ".join(regressions))
        return 1
    logger.info("OCR bench: no variant regressed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
