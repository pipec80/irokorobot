"""The parent's windows for a document child (Plan 0093 Task 14d, ADR 0043 decision 4).

A per-unit child (a PDF, a recording) has one window per unit it reports, and until it reports
its first unit actually read each window is longer by ``document_child_start_s``: its start-up,
the file's opening and the OCR's load come before that unit. A fake clock stands in for time.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from server.memory import document_extract
from server.memory.document_extract import ChildWatch
from server.memory.document_gate import DocumentRefusedError, rule_for
from server.settings import settings

pytestmark = pytest.mark.unit

_TOKEN = "canarytoken"  # noqa: S105 - a test canary, not a credential
_STALL_S = 10.0
_START_S = 100.0
_TOTAL = 40


class _Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(document_extract, "time", SimpleNamespace(monotonic=fake.monotonic))
    monkeypatch.setattr(settings, "document_unit_stall_s", _STALL_S)
    monkeypatch.setattr(settings, "document_child_start_s", _START_S)
    return fake


def _watch(suffix: str = ".pdf") -> ChildWatch:
    return ChildWatch(rule_for(Path(f"x{suffix}")), _TOKEN, None)


def _tell(watch: ChildWatch, done: int, total: int = _TOTAL) -> None:
    watch.hear(f"{_TOKEN} progress {done} {total}")


def test_before_the_first_unit_the_child_has_the_stall_and_the_start_allowance(
    clock: _Clock,
) -> None:
    watch = _watch()

    assert watch.remaining() == pytest.approx(_STALL_S + _START_S)
    clock.now += 50.0
    assert watch.remaining() == pytest.approx(_STALL_S + _START_S - 50.0)


def test_the_page_count_report_is_not_a_unit_read(clock: _Clock) -> None:
    watch = _watch()
    clock.now += 40.0

    _tell(watch, 0)  # «0 of 40»: the pages counted, the OCR not yet loaded

    assert watch.remaining() == pytest.approx(_STALL_S + _START_S)
    clock.now += _STALL_S + _START_S + 1.0
    assert watch.remaining() < 0


def test_after_the_first_unit_read_each_window_is_the_stall_alone(clock: _Clock) -> None:
    watch = _watch()
    _tell(watch, 0)
    clock.now += 70.0  # a slow first page, inside its longer window

    _tell(watch, 1)

    assert watch.remaining() == pytest.approx(_STALL_S)
    clock.now += 4.0
    _tell(watch, 2)
    assert watch.remaining() == pytest.approx(_STALL_S)


def test_a_range_starting_at_unit_n_has_the_allowance_until_its_first_reported_unit(
    clock: _Clock,
) -> None:
    watch = _watch()
    _tell(watch, 0)  # the batch opened the file and counted its pages
    clock.now += 80.0

    assert watch.remaining() == pytest.approx(_STALL_S + _START_S - 80.0)
    _tell(watch, 21)  # the batch's first page is the 21st: ``done`` is its number plus one

    assert watch.run.done == 21
    assert watch.remaining() == pytest.approx(_STALL_S)


def test_a_recording_has_the_same_allowance(clock: _Clock) -> None:
    watch = _watch(".wav")

    assert watch.remaining() == pytest.approx(_STALL_S + _START_S)
    _tell(watch, 0, 12)
    _tell(watch, 1, 12)
    assert watch.remaining() == pytest.approx(_STALL_S)


def test_a_child_that_never_reports_dies_at_the_stall_plus_the_start(clock: _Clock) -> None:
    watch = _watch()

    clock.now += _STALL_S + _START_S - 0.5
    assert watch.remaining() > 0
    clock.now += 1.0
    assert watch.remaining() < 0


def test_a_repeated_report_of_the_first_unit_does_not_bring_the_allowance_back(
    clock: _Clock,
) -> None:
    watch = _watch()
    _tell(watch, 1)
    clock.now += 5.0

    _tell(watch, 1)  # a repeat buys nothing

    assert watch.remaining() == pytest.approx(_STALL_S - 5.0)


def test_a_report_that_cannot_be_true_is_still_refused_in_the_allowance(clock: _Clock) -> None:
    watch = _watch()

    with pytest.raises(DocumentRefusedError):
        _tell(watch, 5, 1_000_000)  # a total over the page cap


def test_a_whole_run_child_keeps_the_extract_timeout(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 20.0)
    watch = _watch(".docx")

    assert watch.remaining() == pytest.approx(20.0)
    _tell(watch, 1, 3)  # a report buys no window and no allowance
    assert watch.remaining() == pytest.approx(20.0)
