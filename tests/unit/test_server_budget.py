"""The server budget of Plan 0097 Task 14 (``scripts/server_budget.py``).

The server is an ``httpx.MockTransport``, the processes are a fake sampler and the question's WAV
is a tone: nothing is started but, in one test, the sampler's own PowerShell.

Audio contract of every WAV here: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import sys
from typing import TYPE_CHECKING, Any
import wave

import httpx
import pytest
from server.cognition.intent_resolution import resolve_information_need
from server.cognition.response_plan import UNCLEAR_SPEECH_PHRASE, InformationNeed
from server.exceptions import AudioContractError, TTSError
from server.settings import settings

from scripts import server_budget
from scripts.harness_protocol import REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator
    from pathlib import Path

SERVER_PID = 4321
_MB = 1_000_000


@pytest.fixture(autouse=True)
def _log_levels_restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Undo what ``main()`` does to the process's loggers, or later tests would miss their records."""
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    levels = {name: logging.getLogger(name).level for name in ("server", "httpx")}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def _wav(rate: int = 16_000, seconds: float = 0.5) -> bytes:
    """A silent WAV, mono int16, at *rate*."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


def _row(pid: int, name: str, mb: int | None, cpu: float | None) -> dict[str, object]:
    memory = None if mb is None else mb * _MB
    return {"Id": pid, "ProcessName": name, "WorkingSet64": memory, "CPU": cpu}


def _sampler(
    *, alive: bool = True, runner: bool = True, dies: Callable[[], bool] = lambda: False
) -> Callable[[int], AsyncGenerator[server_budget.Sample]]:
    """A server that grows 1 CPU second and 10 MB per sample, beside one Ollama."""

    async def samples(_pid: int) -> AsyncGenerator[server_budget.Sample]:
        step = 0
        while True:
            if dies():
                raise server_budget.BudgetError("the process sampler stopped")
            rows = [_row(900, "ollama", 100, 0.0)]
            if runner:
                rows.append(_row(901, "llama-server", 400, 2.0 * step))
            if alive:
                rows.append(_row(SERVER_PID, "python", 100 + 10 * step, 1.0 * step))
            yield server_budget.parse_processes(json.dumps(rows))
            step += 1
            await asyncio.sleep(0.01)

    return samples


def _turn_reply(reply: str = "Por la luz.") -> httpx.Response:
    return httpx.Response(200, json={"llm_response": reply, "text_heard": "x"})


def _server(limit: int = 100) -> httpx.MockTransport:
    """A server that refuses with 503 whatever is above *limit* turns at once."""
    in_flight = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if in_flight >= limit:
            return httpx.Response(503, text="Service Unavailable")
        in_flight += 1
        try:
            await request.aread()
            await asyncio.sleep(0.15)
        finally:
            in_flight -= 1
        return _turn_reply()

    return httpx.MockTransport(handle)


@pytest.mark.unit
def test_the_parser_reads_one_object_and_a_list() -> None:
    one = json.dumps(_row(7, "python", 3, 1.5))

    assert server_budget.parse_processes(one) == (
        server_budget.ProcessSample(pid=7, name="python", memory_bytes=3 * _MB, cpu_s=1.5),
    )
    two = json.dumps([_row(7, "python", 3, 1.5), _row(8, "ollama", 4, 2)])
    assert [p.pid for p in server_budget.parse_processes(two)] == [7, 8]


@pytest.mark.unit
def test_the_parser_bears_missing_fields_and_no_process() -> None:
    text = json.dumps([{"Id": 7}, {"ProcessName": "ghost"}, _row(8, "ollama", None, None)])

    assert server_budget.parse_processes(text) == (
        server_budget.ProcessSample(pid=7, name="", memory_bytes=None, cpu_s=None),
        server_budget.ProcessSample(pid=8, name="ollama", memory_bytes=None, cpu_s=None),
    )
    assert server_budget.parse_processes("[]") == ()
    assert server_budget.parse_processes("  \r\n") == ()


@pytest.mark.unit
def test_usage_separates_the_server_from_ollama() -> None:
    def at(mb: int, cpu: float, ollama_cpu: float) -> tuple:
        rows = [_row(1, "python", mb, cpu), _row(2, "ollama app", 50, ollama_cpu)]
        return server_budget.parse_processes(json.dumps(rows))

    used = server_budget.usage(
        [(10.0, at(100, 1.0, 0.0)), (11.0, at(300, 2.0, 4.0)), (12.0, at(200, 3.0, 8.0))], cpus=8
    )

    assert (used.server_peak_mb, used.ollama_peak_mb) == (300.0, 50.0)
    assert used.server_cpu_percent == 12.5  # 2 s of CPU in 2 s on 8 processors
    assert used.ollama_cpu_percent == 50.0


@pytest.mark.unit
def test_usage_without_two_samples_has_no_cpu() -> None:
    used = server_budget.usage([(1.0, ())], cpus=8)

    assert used == server_budget.Usage(None, None, None, None)


def _level(at_once: int, *, ended: int | None = None, slowest: float = 0.1, missed: int = 0):
    return server_budget.LevelResult(
        at_once=at_once,
        statuses={"200": at_once if ended is None else ended},
        ended=at_once if ended is None else ended,
        p50_s=1.0,
        p95_s=2.0,
        health_slowest_s=slowest,
        health_missed=missed,
        usage=server_budget.Usage(1.0, 1.0, 1.0, 1.0),
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "levels,limit",
    [
        ([_level(1), _level(2), _level(4), _level(8)], 16),
        ([_level(1), _level(2), _level(4), _level(8, ended=7)], 8),
        ([_level(8, slowest=2.0)], 16),
        ([_level(4), _level(8, slowest=2.1)], 8),
        ([_level(4), _level(8, missed=1)], 8),
        ([_level(1)], 8),  # never under 8
        ([_level(8, ended=0)], 8),
        # It stops at the first level that fails: a later pass is luck, not room.
        ([_level(1), _level(2), _level(4, ended=3), _level(8)], 8),
        ([_level(1, missed=1), _level(8)], 8),
    ],
)
def test_the_recommended_limit(levels: list, limit: int) -> None:
    assert server_budget.recommended_concurrency(levels) == limit


@pytest.mark.unit
def test_the_question_is_an_ordinary_one() -> None:
    resolution = resolve_information_need(
        server_budget.QUESTION,
        recall=True,
        sensitive=True,
        secrets=True,
        alta=True,
        occurred=True,
        documents=True,
        reading=True,
        changes=True,
    )

    assert resolution.need is InformationNeed.GENERIC_CONVERSATION


@pytest.mark.unit
def test_a_synthesizer_outside_the_contract_is_refused() -> None:
    assert server_budget.checked_wav(_wav()) == _wav()
    with pytest.raises(AudioContractError):
        server_budget.checked_wav(_wav(rate=22_050))


async def _budget(transport: httpx.MockTransport, **sampled: Any) -> server_budget.Budget:
    async def question() -> bytes:
        return _wav()

    return await server_budget.run_budget(
        SERVER_PID,
        url="http://127.0.0.1:8000",
        sampler=_sampler(**sampled),
        question=question,
        transport=transport,
        health_interval_s=0.01,
    )


@pytest.mark.integration
async def test_every_level_is_measured() -> None:
    budget = await _budget(_server())

    assert [level.at_once for level in budget.levels] == [1, 2, 4, 8]
    assert all(level.ended == level.at_once for level in budget.levels)
    assert all(level.statuses == {"200": level.at_once} for level in budget.levels)
    assert all(level.p95_s is not None and level.p95_s > 0 for level in budget.levels)
    assert all(level.usage.server_peak_mb is not None for level in budget.levels)
    assert all(level.usage.ollama_peak_mb == 500.0 for level in budget.levels)
    assert server_budget.recommended_concurrency(budget.levels) == 16


@pytest.mark.integration
async def test_a_503_is_a_refused_turn() -> None:
    budget = await _budget(_server(limit=2))

    four = budget.levels[2]
    assert four.ended == 2
    assert four.statuses == {"200": 2, "503 refused": 2}
    assert server_budget.recommended_concurrency(budget.levels) == 8


@pytest.mark.integration
async def test_fallback_replies_timeouts_and_a_missed_health_are_counted() -> None:
    turns = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turns
        if request.url.path == "/health":
            if turns > 1:
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json={"status": "ok"})
        turns += 1
        if turns == 1:
            return _turn_reply()  # the warm-up
        if turns == 2:
            return _turn_reply(settings.llm_fallback_phrase)
        raise httpx.ReadTimeout("slow", request=request)

    budget = await _budget(httpx.MockTransport(handle))

    assert budget.levels[0].statuses == {"200 fallback": 1}
    assert budget.levels[1].statuses == {"timeout": 2}
    assert budget.levels[1].p95_s is None
    assert budget.levels[1].health_missed >= 1


@pytest.mark.integration
async def test_a_pid_that_is_not_alive_is_refused() -> None:
    with pytest.raises(server_budget.BudgetError, match="not alive"):
        await _budget(_server(), alive=False)


@pytest.mark.integration
async def test_a_first_turn_that_fails_stops_the_run() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.url.path == "/health" else 500, json={})

    with pytest.raises(server_budget.BudgetError, match="first turn"):
        await _budget(httpx.MockTransport(handle))


@pytest.mark.integration
async def test_a_server_that_does_not_answer_is_refused() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(server_budget.BudgetError, match="does not answer"):
        await _budget(httpx.MockTransport(handle))


@pytest.mark.integration
async def test_the_report_names_no_path_and_no_address() -> None:
    budget = await _budget(_server())

    report = server_budget.render(budget)

    assert "Recommended UVICORN_LIMIT_CONCURRENCY: 16" in report
    assert "No model runner" not in report
    assert "cannot tell" in report  # which server has the scratch database open
    assert "127.0.0.1" not in report
    assert str(settings.models_dir.resolve()) not in report
    assert os.sep + "Users" + os.sep not in report


@pytest.mark.unit
def test_main_never_overwrites_a_report(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text("first", encoding="utf-8")

    argv = _argv(_scratch_database(tmp_path), report)
    assert server_budget.main(argv) == 2
    assert report.read_text(encoding="utf-8") == "first"


@pytest.mark.process
@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell") is None, reason="needs PowerShell"
)
async def test_the_real_sampler_sees_this_process() -> None:
    samples = server_budget.powershell_samples(os.getpid())
    try:
        first = await asyncio.wait_for(anext(samples), 60)
        second = await asyncio.wait_for(anext(samples), 60)
    finally:
        await samples.aclose()

    mine = [p for p in first if p.pid == os.getpid()]
    assert mine
    assert mine[0].memory_bytes is not None
    assert mine[0].cpu_s is not None
    assert any(p.pid == os.getpid() for p in second)


def _scratch_database(tmp_path: Path) -> Path:
    """A scratch database as a running server leaves it: a ``-wal`` beside it."""
    database = tmp_path / "scratch.db"
    database.write_bytes(b"")
    (tmp_path / "scratch.db-wal").write_bytes(b"")
    return database


def _argv(database: Path, report: Path) -> list[str]:
    return ["--pid", str(SERVER_PID), "--scratch-db", str(database), "--out", str(report)]


@pytest.mark.unit
def test_the_model_runner_is_counted_with_ollama_not_with_the_server() -> None:
    def at(cpu: float) -> server_budget.Sample:
        rows = [
            _row(1, "python", 300, cpu),
            _row(2, "ollama", 100, 0.0),
            _row(3, "llama-server", 2000, 4.0 * cpu),
        ]
        return server_budget.parse_processes(json.dumps(rows))

    used = server_budget.usage([(0.0, at(0.0)), (1.0, at(1.0))], cpus=8)

    assert (used.server_peak_mb, used.ollama_peak_mb) == (300.0, 2100.0)
    assert (used.server_cpu_percent, used.ollama_cpu_percent) == (12.5, 50.0)


@pytest.mark.unit
def test_the_sampler_asks_for_the_model_runner_by_name() -> None:
    assert "'ollama*','llama-server*'" in server_budget._SAMPLER


@pytest.mark.integration
async def test_a_run_that_never_saw_the_model_runner_says_so() -> None:
    seen = await _budget(_server())
    unseen = await _budget(_server(), runner=False)

    assert seen.runner_seen
    assert not unseen.runner_seen
    assert "No model runner" in server_budget.render(unseen)


def _replying_at_eight(phrase: str) -> httpx.MockTransport:
    """Good answers until the eighth level (turn 9 on, after the warm-up and 1 + 2 + 4)."""
    turns = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turns
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        turns += 1
        return _turn_reply() if turns <= 8 else _turn_reply(phrase)

    return httpx.MockTransport(handle)


@pytest.mark.integration
@pytest.mark.parametrize(
    "phrase,status",
    [
        (settings.llm_fallback_phrase, "200 fallback"),
        (UNCLEAR_SPEECH_PHRASE, "200 unclear"),
    ],
)
async def test_only_a_turn_the_model_answered_has_ended(phrase: str, status: str) -> None:
    budget = await _budget(_replying_at_eight(phrase))

    eight = budget.levels[3]
    assert (eight.ended, eight.statuses) == (0, {status: 8})
    assert server_budget.recommended_concurrency(budget.levels) == 8


@pytest.mark.integration
@pytest.mark.parametrize("phrase", [settings.llm_fallback_phrase, UNCLEAR_SPEECH_PHRASE])
async def test_the_warm_up_refuses_a_turn_the_model_did_not_answer(phrase: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return _turn_reply(phrase)

    with pytest.raises(server_budget.BudgetError, match="first turn"):
        await _budget(httpx.MockTransport(handle))


@pytest.mark.unit
def test_the_scratch_database_must_be_open_and_outside_data(tmp_path: Path) -> None:
    server_budget.refuse_scratch_database(_scratch_database(tmp_path))

    with pytest.raises(server_budget.BudgetError, match="data folder"):
        server_budget.refuse_scratch_database(REPO_ROOT / "data" / "scratch.db")
    closed = tmp_path / "closed.db"
    closed.write_bytes(b"")
    with pytest.raises(server_budget.BudgetError, match="not open"):
        server_budget.refuse_scratch_database(closed)


@pytest.mark.unit
def test_main_requires_and_checks_the_scratch_database(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    with pytest.raises(SystemExit) as missing:
        server_budget.main(["--pid", str(SERVER_PID), "--out", str(report)])

    assert missing.value.code == 2
    assert server_budget.main(_argv(tmp_path / "nobody.db", report)) == 2
    assert not report.exists()


@pytest.mark.integration
async def test_a_sampler_that_dies_keeps_the_levels_measured() -> None:
    turns = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turns
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        turns += 1
        return _turn_reply()

    # Warm-up, 1 and 2 are four turns: the sampler dies when the level of four posts.
    budget = await _budget(httpx.MockTransport(handle), dies=lambda: turns > 4)

    assert [level.at_once for level in budget.levels] == [1, 2]
    assert budget.stopped == "the process sampler stopped"
    report = server_budget.render(budget)
    assert "INCOMPLETE" in report
    assert "Recommended UVICORN_LIMIT_CONCURRENCY: not given" in report


@pytest.mark.integration
async def test_a_synthesizer_that_fails_ends_with_a_closed_message() -> None:
    async def question() -> bytes:
        raise TTSError("C:/somewhere/voice.onnx")

    with pytest.raises(server_budget.BudgetError) as refused:
        await server_budget.run_budget(
            SERVER_PID,
            url="http://127.0.0.1:8000",
            sampler=_sampler(),
            question=question,
            transport=_server(),
        )

    assert str(refused.value) == "the question could not be spoken (TTSError)"


@pytest.mark.unit
def test_an_incomplete_measurement_exits_2_and_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stopped(*_args: object, **_kwargs: object) -> server_budget.Budget:
        return server_budget.Budget(
            levels=(_level(1),),
            question_s=1.0,
            runner_seen=True,
            stopped="the process sampler stopped",
        )

    monkeypatch.setattr(server_budget, "run_budget", stopped)
    report = tmp_path / "report.md"

    assert server_budget.main(_argv(_scratch_database(tmp_path), report)) == 2
    assert "INCOMPLETE" in report.read_text(encoding="utf-8")
