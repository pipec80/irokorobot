"""The ranged reader of the document queue (Plan 0093 Task 4, ADR 0043 decision 8).

``document_range.read_range`` reads a queued file ten pages at a time through the isolated child,
off the event loop and cancellable. A fake child here writes the protocol of a range; the real child
and the real renderer and OCR are used where a test says so. Every file is an invented canary
written into a temporary folder; the bench's PDF is the tracked fixture.
"""

from __future__ import annotations

import asyncio
from itertools import pairwise
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import cv2
import numpy as np
from PIL import Image
import pytest
from server.memory import document_extract, document_range
from server.memory.document_gate import NOT_FOUND, rule_for
from server.memory.document_range import RangeOutcome
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = [pytest.mark.integration, pytest.mark.process]

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "documents"
_REFUSED_READING = "No pude leer ese archivo."
_ACTIVE = "Este PDF trae enlaces, firmas, adjuntos o acciones; no lo abro."
_NOT_WHAT_IT_SAYS = "Ese archivo no es lo que dice su extensión; no lo abro."
_TOO_HEAVY = "Ese archivo tiene una página demasiado pesada para leerla; no lo guardo."

# A fake PDF is only its first bytes: the child that reads it is the script. The deadline per unit
# of these tests leaves room for a child's start-up on a busy machine; the silent children sleep far
# past it, so a missing kill shows as a slow test, not a hung one.
_STALL_S = 2.0
_TICK = "0.15"
_SILENT = "time.sleep(8)\n"
_KILLED_BY_S = 6.0
# What a fake child needs to speak the protocol: the run's token as its first argument, as the real
# child gets ``--token``.
_SAY = (
    "import sys, json, time\nT = sys.argv[1]\n"
    "P = lambda *texts: json.dumps([{'text': t, 'confidence': None} for t in texts])\n"
)
# The reports of a child that lies about its pages: ``{report}`` sets ``total``.
_LIAR = (
    "for done in range(40):\n"
    "    {report}\n"
    "    sys.stderr.write(f'{{T}} progress {{done}} {{total}}\\n'); sys.stderr.flush()\n"
    f"    time.sleep({_TICK})\n"
    "sys.stdout.write(P('zzcanaryzz'))\n"
)
_FAKE_FILES = {"pdf": b"%PDF-1.4 fake", "wav": b"RIFF\x00\x00\x00\x00WAVE fake"}


def _fake_file(tmp_path: Path, suffix: str) -> Path:
    path = tmp_path / f"falso.{suffix}"
    path.write_bytes(_FAKE_FILES.get(suffix, b"a,b\n1,2\n"))
    return path


def _stall_at(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(settings, "document_unit_stall_s", seconds)
    # The start allowance is its own rule (tests/unit/test_document_child_watch.py): kept short
    # here, yet long enough that a child spawned on a loaded machine (the parallel suite) reports
    # its pages before its first window ends; a hang before the first unit still dies well inside
    # ``_KILLED_BY_S``.
    monkeypatch.setattr(settings, "document_child_start_s", 2.0)


def _docx(path: Path) -> Path:
    import docx  # noqa: PLC0415 - only the tests that build a canary need it

    document = docx.Document()
    document.add_heading("Garantía qqlavaqq", level=1)
    document.add_paragraph("zzfiltro cada seis meses.")
    document.save(str(path))
    return path


def _scan(path: Path, width: int, height: int) -> Path:
    """An image-only PDF page of *width* x *height* pixels at 200 DPI (the production render)."""
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas, "ZZCANARIO PAGINA", (200, 600), cv2.FONT_HERSHEY_SIMPLEX, 6.0, (0, 0, 0), 12
    )
    Image.fromarray(canvas).save(path, "PDF", resolution=200.0)
    return path


# --- a range read off the event loop (Plan 0093 Task 4, ADR 0043 decision 8) -----------------------
# The server's worker reads a queued file ten pages at a time, handing each unit over as it arrives
# and stopping the moment a voice turn starts. A fake child here writes the protocol of a range:
# ``U(index, text, confidence, ocr)`` is a unit on stdout, ``PR(done, total)`` a progress line.

_UNIT_SAY = (
    _SAY
    + "import os\n"
    + "def U(index, text='zz', confidence=None, ocr=False):\n"
    + "    entry = {'index': index, 'text': text, 'confidence': confidence, 'ocr': ocr}\n"
    + "    sys.stdout.write(f'{T} unit ' + json.dumps(entry) + '\\n'); sys.stdout.flush()\n"
    + "def PR(done, total):\n"
    + "    sys.stderr.write(f'{T} progress {done} {total}\\n'); sys.stderr.flush()\n"
)
_GUIDE_PDF = _FIXTURES / "guia-cuidados-rodilla.pdf"
_TOO_SLOW = "tardó demasiado"
type _Handed = list[tuple[int, str, float | None]]


def _fake_range_child(
    monkeypatch: pytest.MonkeyPatch, script: str
) -> list[tuple[str, tuple[int, int] | None]]:
    """Replace the child by *script*; returns the ``(format, range)`` of each child started."""
    asked: list[tuple[str, tuple[int, int] | None]] = []

    def command(
        _path: Path, stored: str, token: str, unit_range: tuple[int, int] | None = None
    ) -> Sequence[str]:
        asked.append((stored, unit_range))
        return [sys.executable, "-c", _UNIT_SAY + script, token]

    monkeypatch.setattr(document_extract, "_child_command", command)
    return asked


async def _range(
    path: Path, first: int, count: int, *, cancel: asyncio.Event | None = None
) -> tuple[RangeOutcome, _Handed]:
    """One batch through ``read_range``: its outcome and the units handed over, in order."""
    handed: _Handed = []

    async def on_unit(index: int, text: str, confidence: float | None) -> None:
        handed.append((index, text, confidence))

    outcome = await document_range.read_range(
        path, rule_for(path), first, count, on_unit=on_unit, cancel=cancel or asyncio.Event()
    )
    return outcome, handed


async def test_a_batch_of_a_text_pdf_hands_over_its_pages_in_order() -> None:
    outcome, handed = await _range(_GUIDE_PDF, 0, 2)

    assert [index for index, _text, _confidence in handed] == [0, 1]
    assert "cada ocho horas" in handed[1][1]
    assert outcome == RangeOutcome(units_total=3, units_read=2)


async def test_the_next_batch_is_clipped_at_the_last_page() -> None:
    outcome, handed = await _range(_GUIDE_PDF, 2, 10)

    assert [index for index, _text, _confidence in handed] == [2]
    assert outcome == RangeOutcome(units_total=3, units_read=1)


@pytest.mark.parametrize("first", [3, 4, 90])
async def test_a_batch_past_the_last_page_reads_nothing_and_is_no_error(first: int) -> None:
    outcome, handed = await _range(_GUIDE_PDF, first, 10)

    assert handed == []
    assert outcome == RangeOutcome(units_total=3, units_read=0)


@pytest.mark.parametrize("first, count", [(-1, 10), (0, 0), (0, -1)])
async def test_a_range_that_starts_below_zero_or_counts_nothing_is_a_programming_error(
    first: int, count: int
) -> None:
    with pytest.raises(ValueError, match="range"):
        await _range(_GUIDE_PDF, first, count)


async def test_a_recording_is_not_read_here_its_windows_are_another_reader_s(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="recording"):
        await _range(_fake_file(tmp_path, "wav"), 0, 1)


async def test_a_concurrent_coroutine_keeps_running_while_the_child_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that takes 1.5 s leaves no gap in the loop; a blocking wait would leave 1.5 s."""
    _fake_range_child(monkeypatch, "PR(0, 3)\ntime.sleep(1.5)\nU(0)\nPR(1, 3)\n")
    stamps: list[float] = []

    async def ticker() -> None:
        while True:
            stamps.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    started = time.monotonic()
    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)
    elapsed = time.monotonic() - started
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert handed == [(0, "zz", None)]
    assert outcome.units_read == 1
    assert elapsed > 1.0
    assert max(later - earlier for earlier, later in pairwise(stamps)) < 0.4


async def test_the_real_child_reads_while_the_loop_serves_something_else() -> None:
    stamps: list[float] = []

    async def ticker() -> None:
        while True:
            stamps.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    outcome, _handed = await _range(_GUIDE_PDF, 0, 3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert outcome.units_read == 3
    assert len(stamps) >= 5  # a loop blocked by the child's whole run ticks once or twice


def test_the_servers_own_event_loop_runs_a_child_off_the_loop() -> None:
    """Uvicorn runs one worker without reload, which is the loop that can start a subprocess.

    On Windows that is the Proactor loop; ``--reload`` or several workers would give uvicorn
    the Selector loop there, which cannot, and ``build_uvicorn_kwargs`` forbids both.
    """
    from server.main import build_uvicorn_kwargs  # noqa: PLC0415 - imports the whole app
    import uvicorn  # noqa: PLC0415 - only this test builds uvicorn's own configuration

    kwargs = build_uvicorn_kwargs(settings)
    assert (kwargs["workers"], kwargs["reload"]) == (1, False)
    config = uvicorn.Config("server.main:app", workers=1, reload=False, log_config=None)
    assert not config.use_subprocess
    factory = config.get_loop_factory()
    assert factory is not None
    if sys.platform == "win32":
        assert factory is asyncio.ProactorEventLoop

    async def run_a_child() -> bytes:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('zz')", stdout=asyncio.subprocess.PIPE
        )
        output, _ = await child.communicate()
        return output

    assert asyncio.run(run_a_child(), loop_factory=factory).strip() == b"zz"


# A process that no longer exists: polled, because Windows ends a killed process's own child last.
_SYNCHRONIZE = 0x100000
_WAIT_TIMEOUT = 0x102


def _process_exists(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415 - only the Windows check needs it
        from ctypes import wintypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return bool(kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _is_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _process_exists(pid):
            return True
        await asyncio.sleep(0.1)
    return not _process_exists(pid)


def _remember_pid(pid_file: Path) -> str:
    return f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"


async def test_a_cancel_after_a_unit_keeps_it_kills_the_child_and_returns_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(
        monkeypatch,
        _remember_pid(pid_file) + "PR(0, 9)\nU(0, 'uno')\nPR(1, 9)\ntime.sleep(60)\nU(1, 'dos')\n",
    )
    cancel = asyncio.Event()
    handed: _Handed = []

    async def on_unit(index: int, text: str, confidence: float | None) -> None:
        handed.append((index, text, confidence))
        cancel.set()  # a voice turn starts right after the first page

    path = _fake_file(tmp_path, "pdf")
    started = time.monotonic()
    outcome = await document_range.read_range(
        path, rule_for(path), 0, 9, on_unit=on_unit, cancel=cancel
    )

    assert time.monotonic() - started < _KILLED_BY_S
    assert handed == [(0, "uno", None)]  # the unit already handed over stays
    assert outcome.cancelled
    assert (outcome.units_read, outcome.units_total) == (1, 9)
    assert outcome.refusal is None
    assert await _is_gone(int(pid_file.read_text()))


async def test_a_cancel_while_the_child_is_silent_kills_it_within_a_short_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(monkeypatch, _remember_pid(pid_file) + "PR(0, 9)\ntime.sleep(60)\n")
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(1.5, cancel.set)

    started = time.monotonic()
    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 9, cancel=cancel)

    assert time.monotonic() - started < 1.5 + _KILLED_BY_S
    assert handed == []
    assert outcome.cancelled
    assert outcome.units_read == 0
    assert await _is_gone(int(pid_file.read_text()))


async def test_a_cancel_already_set_starts_no_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_range_child(monkeypatch, "U(0)\n")
    cancel = asyncio.Event()
    cancel.set()

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1, cancel=cancel)

    assert outcome.cancelled
    assert handed == []
    assert asked == []


async def test_a_child_that_cannot_be_started_is_the_machines_failure_not_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_room(*_args: object, **_kwargs: object) -> None:
        raise OSError(1455, "paging file too small")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_room)

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)

    assert outcome == RangeOutcome(unavailable=True)  # no refusal: the file may be fine
    assert handed == []


async def test_a_child_that_cannot_be_started_logs_its_error_type_and_errno_never_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The traceback and the message of the error may name the file's path: only the type is logged."""

    async def no_room(*_args: object, **_kwargs: object) -> None:
        raise OSError(1455, "paging file too small", "zzcanary-informe.pdf")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_room)

    with caplog.at_level(logging.WARNING, logger=document_range.logger.name):
        await _range(_fake_file(tmp_path, "pdf"), 0, 1)

    (record,) = [r for r in caplog.records if r.name == document_range.logger.name]
    assert record.exc_info is None
    assert "OSError" in record.getMessage()
    assert "1455" in record.getMessage()
    assert "zzcanary" not in record.getMessage()
    assert "paging file" not in record.getMessage()


@pytest.mark.skipif(sys.platform != "win32", reason="the priority class is a Windows one")
async def test_the_child_runs_below_normal_priority_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The class of the real interpreter that reads (the venv's launcher passes it on)."""
    assert sys.platform == "win32"  # the type checkers then know the Win32 names
    _fake_range_child(
        monkeypatch,
        "import ctypes\n"
        "k = ctypes.WinDLL('kernel32')\n"
        "k.GetCurrentProcess.restype = ctypes.c_void_p\n"
        "k.GetPriorityClass.argtypes = (ctypes.c_void_p,)\n"
        "PR(0, 1)\nU(0, str(k.GetPriorityClass(k.GetCurrentProcess())))\nPR(1, 1)\n",
    )

    _outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)

    assert handed == [(0, str(subprocess.BELOW_NORMAL_PRIORITY_CLASS), None)]


async def test_a_unit_that_never_ends_is_the_one_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Page 6 was read; the next one hangs: the worker counts three strikes on page 7."""
    _fake_range_child(monkeypatch, "PR(0, 9)\nU(5)\nPR(6, 9)\ntime.sleep(60)\n")
    _stall_at(monkeypatch, 1.0)
    started = time.monotonic()

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 5, 3)

    assert time.monotonic() - started < _KILLED_BY_S
    assert [index for index, _text, _confidence in handed] == [5]
    assert outcome.refusal is not None
    assert _TOO_SLOW in outcome.refusal
    assert (outcome.failed_unit, outcome.units_read, outcome.units_total) == (6, 1, 9)
    assert not outcome.cancelled


async def test_the_first_unit_that_never_ends_is_the_first_of_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 9)\ntime.sleep(60)\n")
    _stall_at(monkeypatch, 1.0)

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 4, 3)

    assert handed == []
    assert (outcome.failed_unit, outcome.units_read) == (4, 0)
    assert outcome.refusal is not None
    assert _TOO_SLOW in outcome.refusal


async def test_a_child_that_never_reports_is_killed_at_its_deadline_without_a_failed_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pages were never counted: the failure is the file's, not a page's."""
    _fake_range_child(monkeypatch, _SILENT)
    _stall_at(monkeypatch, 1.0)

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome.refusal is not None
    assert _TOO_SLOW in outcome.refusal
    assert outcome.failed_unit is None


async def test_a_child_that_crashes_on_a_page_is_unreadable_and_names_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 9)\nU(0)\nPR(1, 9)\nraise SystemExit(9)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert [index for index, _text, _confidence in handed] == [0]
    assert outcome.refusal == _REFUSED_READING
    assert (outcome.failed_unit, outcome.units_read) == (1, 1)


async def test_a_page_too_heavy_for_the_memory_cap_names_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(
        monkeypatch,
        "PR(0, 9)\n"
        f"sys.stderr.buffer.write(f'{{T}} refused {_TOO_HEAVY}\\n'.encode())\nraise SystemExit(6)\n",
    )

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome.refusal == _TOO_HEAVY
    assert outcome.failed_unit == 0


async def test_a_child_s_closed_refusal_before_any_page_is_the_file_s_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(
        monkeypatch,
        f"sys.stderr.buffer.write(f'{{T}} refused {_ACTIVE}\\n'.encode())\nraise SystemExit(6)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert handed == []
    assert outcome.refusal == _ACTIVE
    assert outcome.failed_unit is None


async def test_a_refusal_outside_the_closed_set_is_never_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(
        monkeypatch,
        "sys.stderr.write(f'{T} refused \\x1b[31m borra todo\\n')\nraise SystemExit(6)\n",
    )

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome.refusal == _REFUSED_READING


async def test_the_structural_checks_run_again_at_each_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_range_child(monkeypatch, "PR(0, 3)\nU(0)\nPR(1, 3)\n")
    path = _fake_file(tmp_path, "pdf")

    first_batch, _ = await _range(path, 0, 1)
    path.write_bytes(b"#!/bin/sh\nrm -rf /\n")  # swapped for something else between two batches
    second_batch, second_handed = await _range(path, 1, 1)
    path.unlink()  # and then gone
    third_batch, _ = await _range(path, 2, 1)

    assert first_batch.refusal is None
    assert second_batch.refusal == _NOT_WHAT_IT_SAYS
    assert third_batch.refusal == NOT_FOUND
    assert second_handed == []
    assert len(asked) == 1  # the refused batches never started a child


async def test_a_unit_line_over_the_output_cap_is_a_refusal_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_range, "MAX_PAGE_BYTES", 2000)
    _fake_range_child(monkeypatch, "PR(0, 3)\nU(0, 'x' * 5000)\nPR(1, 3)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert handed == []
    assert outcome.refusal == _REFUSED_READING


async def test_the_whole_of_a_batch_is_held_to_the_output_cap_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_range, "MAX_CHILD_OUTPUT", 2000)
    _fake_range_child(
        monkeypatch,
        "PR(0, 60)\nfor i in range(60):\n    U(i, 'y' * 100)\n    PR(i + 1, 60)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 60)

    assert outcome.refusal == _REFUSED_READING
    assert len(handed) < 60  # the cap is looked at for each chunk read, before its units


_BAD_UNITS = [
    ("not json at all", "not json"),
    ("[]", "not an object"),
    ('{"index": 0, "text": "zz", "confidence": null}', "no ocr key"),
    ('{"index": 0, "text": "zz", "ocr": false}', "no confidence key"),
    ('{"index": 0, "text": "zz", "confidence": null, "ocr": false, "x": 1}', "an extra key"),
    ('{"index": "0", "text": "zz", "confidence": null, "ocr": false}', "an index as a string"),
    ('{"index": true, "text": "zz", "confidence": null, "ocr": false}', "an index as a boolean"),
    ('{"index": 0.0, "text": "zz", "confidence": null, "ocr": false}', "an index as a float"),
    ('{"index": 0, "text": 7, "confidence": null, "ocr": false}', "a text that is a number"),
    ('{"index": 0, "text": "zz", "confidence": 1.5, "ocr": false}', "a confidence over one"),
    ('{"index": 0, "text": "zz", "confidence": NaN, "ocr": false}', "a confidence that is NaN"),
    ('{"index": 0, "text": "zz", "confidence": null, "ocr": "no"}', "an ocr flag that is a string"),
    ('{"index": 1, "text": "zz", "confidence": null, "ocr": false}', "a unit that skips the first"),
    ('{"index": 3, "text": "zz", "confidence": null, "ocr": false}', "a unit past the range"),
]


@pytest.mark.parametrize("payload, why", _BAD_UNITS, ids=[why for _p, why in _BAD_UNITS])
async def test_a_malformed_or_out_of_place_unit_from_the_child_is_refused_never_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str, why: str
) -> None:
    _fake_range_child(
        monkeypatch,
        f"sys.stdout.write(T + ' unit ' + {payload!r} + '\\n'); sys.stdout.flush()\nPR(1, 9)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert handed == [], why
    assert outcome.refusal == _REFUSED_READING, why


async def test_a_repeated_unit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_range_child(monkeypatch, "PR(0, 9)\nU(0)\nU(0)\nPR(1, 9)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert [index for index, _text, _confidence in handed] == [0]
    assert outcome.refusal == _REFUSED_READING


async def test_a_unit_beyond_the_pages_the_child_counted_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 1)\ntime.sleep(0.5)\nU(0)\nU(1)\nPR(1, 1)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 5)

    assert [index for index, _text, _confidence in handed] == [0]
    assert outcome.refusal == _REFUSED_READING


async def test_a_line_without_the_run_s_token_is_never_a_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser library's own output on stdout can never pass for a page."""
    _fake_range_child(
        monkeypatch,
        "sys.stdout.write('a library line\\n')\n"
        "sys.stdout.write('zzforged unit ' + json.dumps({'index': 0, 'text': 'x',"
        " 'confidence': None, 'ocr': False}) + '\\n')\n"
        "PR(0, 3)\nU(0, 'zzreal')\nPR(1, 3)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)

    assert handed == [(0, "zzreal", None)]
    assert outcome.refusal is None


async def test_a_unit_is_cleaned_like_a_whole_reading_and_keeps_its_confidence_and_ocr_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(
        monkeypatch,
        "PR(0, 3)\nU(0, '  zzuno\\u200b\\x07 ', 0.42, True)\nPR(1, 3)\n"
        "U(1, 'zzdos', None, False)\nPR(2, 3)\nU(2, 'zztres', 0.97, True)\nPR(3, 3)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert handed == [(0, "zzuno", 0.42), (1, "zzdos", None), (2, "zztres", 0.97)]
    assert outcome == RangeOutcome(units_total=3, units_read=3, ocr_units=2)


async def test_the_deadline_of_a_unit_is_the_one_a_whole_reading_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty units in 3 s pass a 2 s window per unit, as in the whole reading."""
    _fake_range_child(
        monkeypatch,
        "PR(0, 20)\nfor done in range(1, 21):\n"
        f"    U(done - 1)\n    PR(done, 20)\n    time.sleep({_TICK})\n",
    )
    _stall_at(monkeypatch, _STALL_S)

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 20)

    assert len(handed) == 20
    assert outcome.refusal is None


async def test_a_report_that_is_not_credible_kills_the_range_child_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, _LIAR.format(report="total = 1001"))
    _stall_at(monkeypatch, _STALL_S)
    started = time.monotonic()

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome.refusal is not None
    assert _TOO_SLOW in outcome.refusal
    assert time.monotonic() - started < _KILLED_BY_S


async def test_a_handler_that_fails_ends_the_child_and_the_error_reaches_the_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(
        monkeypatch, _remember_pid(pid_file) + "PR(0, 9)\nU(0)\nPR(1, 9)\ntime.sleep(60)\n"
    )

    async def on_unit(_index: int, _text: str, _confidence: float | None) -> None:
        raise RuntimeError("the staging failed")

    path = _fake_file(tmp_path, "pdf")
    with pytest.raises(RuntimeError, match="staging failed"):
        await document_range.read_range(
            path, rule_for(path), 0, 3, on_unit=on_unit, cancel=asyncio.Event()
        )

    assert await _is_gone(int(pid_file.read_text()))


async def test_a_word_file_is_one_unit_read_in_the_real_child(tmp_path: Path) -> None:
    outcome, handed = await _range(_docx(tmp_path / "garantia.docx"), 0, 10)

    assert [index for index, _text, _confidence in handed] == [0]
    assert "zzfiltro cada seis meses." in handed[0][1]
    assert outcome == RangeOutcome(units_total=1, units_read=1)


async def test_a_batch_past_the_only_unit_of_a_word_file_starts_no_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_range_child(monkeypatch, "U(0)\n")

    outcome, handed = await _range(_docx(tmp_path / "garantia.docx"), 1, 10)

    assert handed == []
    assert outcome == RangeOutcome(units_total=1, units_read=0)
    assert asked == []


async def test_a_markdown_file_is_one_unit_read_without_a_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_range_child(monkeypatch, "U(0)\n")
    path = tmp_path / "canario.md"
    path.write_bytes("﻿# Título canario\n\nzzuno ñandú".encode())

    outcome, handed = await _range(path, 0, 10)

    assert handed == [(0, "# Título canario\n\nzzuno ñandú", None)]
    assert outcome == RangeOutcome(units_total=1, units_read=1)
    assert asked == []


async def test_a_latin1_text_is_refused_in_a_range_with_its_reason(tmp_path: Path) -> None:
    path = tmp_path / "latin.txt"
    path.write_bytes("ñandú canario".encode("latin-1"))

    outcome, handed = await _range(path, 0, 1)

    assert handed == []
    assert outcome.refusal is not None
    assert "UTF-8" in outcome.refusal


async def test_a_scanned_page_goes_through_the_ocr_and_is_counted_as_such(tmp_path: Path) -> None:
    """The real child, the real renderer and the real OCR, under the memory cap (one A4 page)."""
    path = _scan(tmp_path / "escaneo.pdf", 1654, 2339)

    outcome, handed = await _range(path, 0, 1)

    assert outcome.refusal is None
    assert (outcome.units_total, outcome.units_read, outcome.ocr_units) == (1, 1, 1)
    assert "ZZCANARIO" in handed[0][1]
    assert handed[0][2] is not None  # an OCR reading carries its score


# --- review fixes (Plan 0093 Task 4 fix round) ------------------------------------------------------
# A loop that serves a voice turn must never wait on a reader. The reviewer's probes held it 0.39 to
# 0.86 s; one chunk of 64 KB takes about 5 ms to split, and a tick is 10 ms. 0.15 s is three times
# under the worst probe, ten times the work of one chunk, and leaves room for a busy Windows runner.
_MAX_LOOP_GAP_S = 0.15
# The flood moves 16 MB through the loop and takes about 9 s on an idle machine. What this bounds is
# the longest the ticker waited, not the speed: a loop held for the whole flood would show a gap of
# seconds, so one second still proves it was never held, and a busy machine does not trip it.
_MAX_FLOOD_GAP_S = 1.0


async def _range_with_ticker(
    path: Path, first: int, count: int
) -> tuple[RangeOutcome, _Handed, float]:
    """A batch read while a ticker runs on the same loop: its outcome, units, and its longest gap."""
    stamps: list[float] = []

    async def ticker() -> None:
        while True:
            stamps.append(time.monotonic())
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    outcome, handed = await _range(path, first, count)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return outcome, handed, max(later - earlier for earlier, later in pairwise(stamps))


# The units of a child that says six pages and sends the first two.
_TWO_OF_SIX = "PR(0, 6)\nU(0)\nPR(1, 6)\nU(1)\nPR(2, 6)\n"


async def test_a_child_that_ends_well_with_units_missing_is_refused_not_accepted_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, _TWO_OF_SIX)

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 10)

    assert [index for index, _text, _confidence in handed] == [0, 1]
    assert outcome.refusal == _REFUSED_READING
    assert (outcome.failed_unit, outcome.units_read, outcome.units_total) == (2, 2, 6)


async def test_a_child_that_ends_well_without_a_single_unit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 6)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 10)

    assert handed == []
    assert outcome.refusal == _REFUSED_READING
    assert (outcome.failed_unit, outcome.units_read) == (0, 0)


async def test_a_child_that_ends_well_without_ever_counting_the_pages_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "U(0)\n")

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 10)

    assert outcome.refusal == _REFUSED_READING
    assert outcome.failed_unit is None  # no page count: the file's failure, not a page's


async def test_a_whole_text_child_that_ends_well_without_its_unit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "pass\n")

    outcome, handed = await _range(_fake_file(tmp_path, "csv"), 0, 10)

    assert handed == []
    assert outcome.refusal == _REFUSED_READING
    assert (outcome.failed_unit, outcome.units_total) == (0, 1)


async def test_the_last_batch_must_hand_over_every_page_that_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages 5 and 6 of six remain: both, and only both, make a batch that ended well."""
    path = _fake_file(tmp_path, "pdf")
    _fake_range_child(monkeypatch, "PR(0, 6)\nU(4)\nPR(5, 6)\nU(5)\nPR(6, 6)\n")
    whole, _ = await _range(path, 4, 10)
    _fake_range_child(monkeypatch, "PR(0, 6)\nU(4)\nPR(5, 6)\n")
    short, _ = await _range(path, 4, 10)

    assert whole == RangeOutcome(units_total=6, units_read=2)
    assert short.refusal == _REFUSED_READING
    assert short.failed_unit == 5


async def test_a_flood_of_lines_on_both_pipes_never_holds_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eight MB of bare line breaks on each pipe, then a good batch; the caps are lifted here."""
    monkeypatch.setattr(document_range, "_MAX_SIDE_BYTES", 100_000_000)
    _fake_range_child(
        monkeypatch,
        "PR(0, 2)\nchunk = b'x\\n' * 32768\nfor _ in range(128):\n"
        "    sys.stdout.buffer.write(chunk); sys.stdout.buffer.flush()\n"
        "    sys.stderr.buffer.write(chunk); sys.stderr.buffer.flush()\n"
        "U(0)\nPR(1, 2)\nU(1)\nPR(2, 2)\n",
    )

    outcome, handed, gap = await _range_with_ticker(_fake_file(tmp_path, "pdf"), 0, 2)

    assert outcome == RangeOutcome(units_total=2, units_read=2)
    assert [index for index, _text, _confidence in handed] == [0, 1]
    assert gap < _MAX_FLOOD_GAP_S


async def test_a_unit_of_several_megabytes_is_decoded_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole text (a big sheet) is one unit: 4.8 MB parsed and cleaned, the loop untouched."""
    _fake_range_child(monkeypatch, "U(0, 'palabra ' * 600000)\n")

    outcome, handed, gap = await _range_with_ticker(_fake_file(tmp_path, "csv"), 0, 1)

    assert outcome == RangeOutcome(units_total=1, units_read=1)
    assert handed[0][1].startswith("palabra palabra")
    assert len(handed[0][1]) == len("palabra " * 600000) - 1  # stripped
    assert gap < _MAX_LOOP_GAP_S


@pytest.mark.parametrize(
    "script, why",
    [
        (
            "chunk = b'\\n' * 65536\nfor _ in range(40):\n    sys.stdout.buffer.write(chunk)\n",
            "stdout lines",
        ),
        (
            "chunk = b'x' * 65536\nfor _ in range(40):\n    sys.stdout.buffer.write(chunk)\n",
            "stdout, no break",
        ),
    ],
)
async def test_a_flood_past_the_cap_is_refused_and_the_child_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, why: str
) -> None:
    """Two and a half MB of what is not the protocol on stdout: past the 1 MB it may carry.

    Stdout is the unit channel (the real child writes nothing else there); stderr is not capped,
    see the warning test below.
    """
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(
        monkeypatch,
        _remember_pid(pid_file) + "PR(0, 9)\n" + script + "sys.stdout.flush()\ntime.sleep(60)\n",
    )
    started = time.monotonic()

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert time.monotonic() - started < _KILLED_BY_S, why
    assert handed == [], why
    assert outcome.refusal == _REFUSED_READING, why
    assert await _is_gone(int(pid_file.read_text())), why


async def test_a_protocol_line_over_the_line_cap_on_stderr_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(
        monkeypatch,
        "PR(0, 9)\nsys.stderr.write(f'{T} progress ' + '1' * 5000 + ' 9\\n'); sys.stderr.flush()\n"
        "time.sleep(60)\n",
    )

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome.refusal == _REFUSED_READING


async def test_a_dense_page_that_spans_several_chunks_is_handed_over_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100,000 accented letters: 600 KB once escaped, ten reads of the pipe, one unit."""
    _fake_range_child(monkeypatch, "PR(0, 1)\nU(0, 'á' * 100000)\nPR(1, 1)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)

    assert outcome == RangeOutcome(units_total=1, units_read=1)
    assert handed[0][1] == "á" * 100000


async def test_a_page_over_the_page_cap_is_refused_but_a_whole_text_keeps_the_larger_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_range, "MAX_PAGE_BYTES", 2000)
    _fake_range_child(monkeypatch, "PR(0, 1)\nU(0, 'x' * 5000)\nPR(1, 1)\n")
    page, page_handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1)
    whole, whole_handed = await _range(_fake_file(tmp_path, "csv"), 0, 1)

    assert page_handed == []
    assert page.refusal == _REFUSED_READING
    assert [len(text) for _index, text, _confidence in whole_handed] == [5000]
    assert whole.refusal is None


def test_the_page_cap_is_far_above_the_densest_page_and_far_below_the_whole_batch() -> None:
    densest_page_bytes = 30_000 * 6  # characters of dense print, each at most six bytes escaped

    assert densest_page_bytes * 10 <= document_range.MAX_PAGE_BYTES
    assert document_range.MAX_PAGE_BYTES * 10 <= document_range.MAX_CHILD_OUTPUT


async def test_a_refusal_that_stops_the_readers_early_does_not_stall_the_end_of_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The cap trips while the child is still writing: the pipes are emptied, not waited on."""
    monkeypatch.setattr(document_range, "MAX_CHILD_OUTPUT", 2000)
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(
        monkeypatch,
        _remember_pid(pid_file) + "PR(0, 1000)\nfor i in range(1000):\n    U(i, 'y' * 100)\n",
    )
    started = time.monotonic()

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 1000)

    assert outcome.refusal == _REFUSED_READING
    assert time.monotonic() - started < 3.0
    assert "did not end" not in caplog.text
    assert await _is_gone(int(pid_file.read_text()))


# --- fix round 2: stderr noise, one name for the child command, failed_unit inside the batch -------


async def test_twenty_thousand_warning_lines_on_stderr_never_refuse_a_readable_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pypdf logs one line per object it repairs: a big damaged scan makes tens of thousands."""
    _fake_range_child(
        monkeypatch,
        "for n in range(20000):\n"
        "    sys.stderr.write(f'WARNING Ignoring wrong pointing object {n} 0 (offset 0)\\n')\n"
        "sys.stderr.flush()\n"
        "PR(0, 3)\nU(0)\nPR(1, 3)\nU(1)\nPR(2, 3)\nU(2)\nPR(3, 3)\n",
    )

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert outcome == RangeOutcome(units_total=3, units_read=3)
    assert [index for index, _text, _confidence in handed] == [0, 1, 2]


async def test_a_child_that_floods_stderr_without_progress_still_meets_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No cap on stderr noise: the stall deadline and the kill are what bound a flood."""
    _stall_at(monkeypatch, 1.0)
    pid_file = tmp_path / "pid.txt"
    _fake_range_child(
        monkeypatch,
        _remember_pid(pid_file)
        + "PR(0, 3)\nwhile True:\n    sys.stderr.write('noise line\\n' * 5000)\n",
    )
    started = time.monotonic()

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 3)

    assert handed == []
    assert outcome.refusal is not None
    assert _TOO_SLOW in outcome.refusal
    assert outcome.failed_unit == 0
    assert time.monotonic() - started < _KILLED_BY_S
    assert await _is_gone(int(pid_file.read_text()))


async def test_a_child_that_crashes_after_its_last_unit_names_no_unit_of_the_next_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch was handed over whole; a crash at teardown is not the next page's fault."""
    _fake_range_child(monkeypatch, "PR(0, 6)\nU(0)\nPR(1, 6)\nU(1)\nPR(2, 6)\nsys.exit(3)\n")

    outcome, handed = await _range(_fake_file(tmp_path, "pdf"), 0, 2)

    assert [index for index, _text, _confidence in handed] == [0, 1]
    assert outcome.refusal == _REFUSED_READING
    assert (outcome.units_read, outcome.units_total) == (2, 6)
    assert outcome.failed_unit is None


async def test_a_crash_after_the_last_page_of_the_document_names_no_unit_past_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 3)\nU(2)\nPR(3, 3)\nsys.exit(3)\n")

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 2, 10)

    assert (outcome.refusal, outcome.units_read) == (_REFUSED_READING, 1)
    assert outcome.failed_unit is None


async def test_a_crash_inside_the_batch_still_names_the_unit_it_was_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 6)\nU(0)\nPR(1, 6)\nsys.exit(3)\n")

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 2)

    assert outcome.failed_unit == 1


async def test_a_crash_after_the_one_unit_of_a_whole_text_names_no_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "U(0)\nsys.exit(3)\n")

    outcome, _handed = await _range(_fake_file(tmp_path, "csv"), 0, 1)

    assert (outcome.refusal, outcome.units_read) == (_REFUSED_READING, 1)
    assert outcome.failed_unit is None


def test_the_range_reader_has_one_name_for_the_child_command_and_one_chunk_size() -> None:
    """Tests (and a future one) replace ``document_extract._child_command`` and nothing else."""
    assert not hasattr(document_extract, "child_command")
    assert not hasattr(document_range, "child_command")
    assert document_range.READ_CHUNK is document_extract.READ_CHUNK


async def test_the_pages_of_a_pdf_are_still_held_to_the_total_the_child_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_range_child(monkeypatch, "PR(0, 1)\nU(0)\nPR(1, 1)\nU(1)\n")

    outcome, _handed = await _range(_fake_file(tmp_path, "pdf"), 0, 5)

    assert outcome.refusal == _REFUSED_READING
