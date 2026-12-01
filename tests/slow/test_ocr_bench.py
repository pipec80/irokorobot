"""Plan 0092 Task 3: the synthetic camera bench measures the OCR's character error rate.

The pure checks (the distance, the card renderer, the regression logic with a fake reader) run in
CI; the one that reads the cards with the real RapidOCR is slow and skipped if its model is absent.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import numpy as np
import pytest

from scripts import ocr_bench

if TYPE_CHECKING:
    from pathlib import Path


def _blind_reader(frame: np.ndarray) -> list[str]:
    """A fake OCR that reads nothing: every variant ends with a character error rate of 1."""
    del frame
    return []


@pytest.mark.unit
def test_character_error_rate_counts_edits_over_the_reference_length() -> None:
    assert ocr_bench.character_error_rate("Total 12", "Total 12") == 0.0
    assert ocr_bench.character_error_rate("abc", "abd") == pytest.approx(1 / 3)
    assert ocr_bench.character_error_rate("abc", "") == 1.0


@pytest.mark.unit
def test_character_error_rate_collapses_whitespace_but_keeps_case_and_accents() -> None:
    assert ocr_bench.character_error_rate("a  b\nc", "a b c") == 0.0
    assert ocr_bench.character_error_rate("Clinica", "clinica") > 0.0
    assert ocr_bench.character_error_rate("Clínica", "Clinica") > 0.0


@pytest.mark.unit
def test_every_variant_renders_deterministically_and_differs_from_the_clean_card() -> None:
    clean = ocr_bench.render_variant(ocr_bench.CARDS[0], ocr_bench.CLEAN_VARIANT)
    assert clean.ndim == 3
    assert clean.dtype == np.uint8
    for name in ocr_bench.VARIANTS:
        first = ocr_bench.render_variant(ocr_bench.CARDS[0], name)
        again = ocr_bench.render_variant(ocr_bench.CARDS[0], name)
        assert np.array_equal(first, again), name
        if name != ocr_bench.CLEAN_VARIANT:
            assert first.shape != clean.shape or not np.array_equal(first, clean), name


@pytest.mark.unit
def test_the_recorded_values_cover_exactly_the_variants() -> None:
    assert set(ocr_bench.RECORDED_CER) == set(ocr_bench.VARIANTS)


@pytest.mark.unit
def test_a_regression_past_the_recorded_value_names_the_variant() -> None:
    recorded = {"clean": 0.0, "blur": 0.1}
    within = {"clean": 0.0, "blur": 0.1 + ocr_bench.TOLERANCE}
    assert ocr_bench.find_regressions(within, recorded) == []
    worse = {"clean": 0.0, "blur": 0.1 + ocr_bench.TOLERANCE + 0.05}
    assert ocr_bench.find_regressions(worse, recorded) == ["blur"]


@pytest.mark.unit
def test_a_blind_reader_fails_every_variant_and_the_script_exits_non_zero(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    measured = ocr_bench.run_bench(_blind_reader)
    assert set(measured) == set(ocr_bench.VARIANTS)
    assert all(rate == 1.0 for rate in measured.values())

    out = tmp_path / "bench.json"
    with caplog.at_level(logging.INFO):
        code = ocr_bench.main(["--out", str(out)], reader=_blind_reader)

    assert code != 0
    assert "blur" in caplog.text
    assert json.loads(out.read_text(encoding="utf-8"))["cer"]["blur"] == 1.0


@pytest.mark.slow
def test_the_real_ocr_does_not_regress_on_any_variant(tmp_path: Path) -> None:
    pytest.importorskip("rapidocr")
    out = tmp_path / "bench.json"

    code = ocr_bench.main(["--out", str(out)])

    report = json.loads(out.read_text(encoding="utf-8"))
    assert set(report["cer"]) == set(ocr_bench.VARIANTS)
    assert code == 0, report["regressions"]
