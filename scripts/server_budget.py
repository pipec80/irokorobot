"""What the laptop has left while the server answers several turns at once (Plan 0097).

Pipec starts the server (``just run-server``, with ``BRAIN_DB_PATH`` set to a new scratch file in
that terminal so the real database is not open); this script never starts or stops it, and it
opens no database: ``--scratch-db`` names that file only so the script can refuse a run without it.
It samples the memory and CPU of that process, of its children, of every ``ollama*`` process and of
Ollama's model runner (``llama-server``) once a second, and posts one invented question, spoken
by the product's own synthesizer, to ``POST /transcribe`` at 1, 2, 4 and 8 at a time while it
reads ``/health``. No request carries a frame, so nobody is identified.

Audio contract of the question: WAV · 16000 Hz · mono · int16.

Usage:
    just server-budget --pid 12345 --scratch-db C:/temp/iroko-scratch.db
    just server-budget --pid 12345 --scratch-db C:/temp/iroko-scratch.db --out budget.md
"""

from __future__ import annotations

from pathlib import Path
import sys

if __package__ in (None, ""):  # direct execution: ``scripts.*`` needs the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # after the sys.path bootstrap, by design
import asyncio
import base64
from collections import Counter
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
import io
import itertools
import json
import logging
import os
import shutil
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Final
import wave

import httpx
from server.audio_contract import validate_wav_contract
from server.cognition.response_plan import UNCLEAR_SPEECH_PHRASE
from server.exceptions import AudioContractError, TTSError
from server.settings import settings

from scripts.document_bench import code_commit, percentile
from scripts.harness_protocol import folder_refusal
from scripts.scale_bench import write_report
from server import tts

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

DEFAULT_URL: Final = "http://127.0.0.1:8000"
DEFAULT_OUT: Final = Path("docs/evals/0097-server-budget.md")
LEVELS: Final = (1, 2, 4, 8)
#: ``/health`` must answer within this while turns run (Plan 0097).
HEALTH_LIMIT_S: Final = 2.0
#: The recommended ``UVICORN_LIMIT_CONCURRENCY`` is never under this.
MIN_LIMIT: Final = 8
#: An invented, ordinary question: it goes to the model and names nobody.
QUESTION: Final = "¿Me puedes explicar por qué el cielo se ve de color azul?"
_SAMPLE_EVERY_S: Final = 1
#: The first sample waits for the process tree; the CIM query alone takes seconds.
_SAMPLE_WAIT_S: Final = 60.0
_HEALTH_EVERY_S: Final = 1.0
_HEALTH_TIMEOUT_S: Final = 30.0
_TURN_TIMEOUT_S: Final = 900.0
_MB: Final = 1_000_000
#: Ollama's model runner: ``llama-server`` since 0.40, ``ollama_llama_server`` before.
_RUNNER_PREFIXES: Final = ("llama-server", "ollama_llama_server")
#: What is Ollama's and never the server's, by process name: the runner holds the model.
_OLLAMA_PREFIXES: Final = ("ollama", "llama-server")

# Windows PowerShell 5.1, one long-lived process so sampling costs little: the server's own tree
# (found once, the CIM query takes seconds) and every Ollama process, asked by name each second
# because model runners start and stop during a run; one JSON line a second.
# The only value put in it is the process id, an integer.
_SAMPLER: Final = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$tree=@({pid});"
    "$all=@(Get-CimInstance -Query 'SELECT ProcessId,ParentProcessId FROM Win32_Process');"
    "do{{$new=@($all|Where-Object{{$tree -contains $_.ParentProcessId -and "
    "$tree -notcontains $_.ProcessId}}|ForEach-Object{{$_.ProcessId}});$tree+=$new}}"
    "while($new.Count);"
    "while($true){{"
    "$found=@(Get-Process -Id $tree)+@(Get-Process -Name 'ollama*','llama-server*'|"
    "Where-Object{{$tree -notcontains $_.Id}});"
    "ConvertTo-Json -Compress -InputObject @($found|Select-Object Id,ProcessName,WorkingSet64,CPU);"
    "Start-Sleep -Seconds {every}}}"
)


class BudgetError(RuntimeError):
    """The measurement cannot run or cannot go on."""


@dataclass(frozen=True)
class ProcessSample:
    """One process at one instant; what Windows did not say is ``None``."""

    pid: int
    name: str
    memory_bytes: int | None
    cpu_s: float | None  # processor seconds used since it started


type Sample = tuple[ProcessSample, ...]
type Sampler = Callable[[int], AsyncGenerator[Sample]]


@dataclass(frozen=True)
class Usage:
    """Peak memory and mean CPU over one level; CPU is the share of the whole machine."""

    server_peak_mb: float | None
    ollama_peak_mb: float | None
    server_cpu_percent: float | None
    ollama_cpu_percent: float | None


@dataclass(frozen=True)
class Turn:
    """One posted question: how it ended and how long it took."""

    status: str
    ended: bool
    seconds: float


@dataclass(frozen=True)
class LevelResult:
    """What one number of turns at a time gave."""

    at_once: int
    statuses: Mapping[str, int]
    ended: int
    p50_s: float | None
    p95_s: float | None
    health_slowest_s: float
    health_missed: int
    usage: Usage

    @property
    def passed(self) -> bool:
        """Every turn ended and every ``/health`` answered in time."""
        return (
            self.ended == self.at_once
            and self.health_missed == 0
            and self.health_slowest_s <= HEALTH_LIMIT_S
        )


@dataclass(frozen=True)
class Budget:
    """One whole measurement."""

    levels: tuple[LevelResult, ...]
    question_s: float
    runner_seen: bool  # a model runner was in some sample
    stopped: str | None = None  # why the measurement is incomplete


def parse_processes(text: str) -> Sample:
    """Read one ``Get-Process ... | ConvertTo-Json``: one object, a list or nothing.

    A row without an id is dropped; any other missing field is ``None`` (the name, empty).

    Raises:
        ValueError: If *text* is not JSON.
    """
    if not text.strip():
        return ()
    decoded = json.loads(text)
    rows = decoded if isinstance(decoded, list) else [decoded]
    samples: list[ProcessSample] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("Id"), int):
            continue
        memory, cpu = row.get("WorkingSet64"), row.get("CPU")
        samples.append(
            ProcessSample(
                pid=row["Id"],
                name=str(row.get("ProcessName") or ""),
                memory_bytes=memory if isinstance(memory, int) else None,
                cpu_s=float(cpu) if isinstance(cpu, int | float) else None,
            )
        )
    return tuple(samples)


async def powershell_samples(pid: int) -> AsyncGenerator[Sample]:
    """Sample *pid*, its children and Ollama once a second; the one function tied to Windows.

    The PowerShell it starts is stopped when the generator is closed.

    Raises:
        BudgetError: If PowerShell is not there or stops answering.
    """
    powershell = shutil.which("powershell")
    if powershell is None:
        raise BudgetError("Windows PowerShell is not on PATH: processes cannot be sampled")
    script = _SAMPLER.format(pid=int(pid), every=_SAMPLE_EVERY_S)
    process = await asyncio.create_subprocess_exec(
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout = process.stdout
        while stdout is not None and (line := await stdout.readline()):
            try:
                sample = parse_processes(line.decode("utf-8", errors="replace"))
            except ValueError as exc:
                raise BudgetError("the process sampler gave an unreadable sample") from exc
            yield sample
        raise BudgetError("the process sampler stopped")
    finally:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


def _group(sample: Sample, *, ollama: bool) -> list[ProcessSample]:
    return [p for p in sample if p.name.lower().startswith(_OLLAMA_PREFIXES) is ollama]


def _peak_mb(window: Sequence[tuple[float, Sample]], *, ollama: bool) -> float | None:
    totals = [
        sum(p.memory_bytes or 0 for p in group)
        for _, sample in window
        if (group := _group(sample, ollama=ollama))
    ]
    return max(totals) / _MB if totals else None


def _cpu_percent(
    window: Sequence[tuple[float, Sample]], *, ollama: bool, cpus: int
) -> float | None:
    if len(window) < 2:  # noqa: PLR2004 - a rate needs two instants
        return None
    used = 0.0
    for (_, before), (_, after) in itertools.pairwise(window):
        earlier = {p.pid: p.cpu_s for p in _group(before, ollama=ollama)}
        for process in _group(after, ollama=ollama):
            start = earlier.get(process.pid)
            if start is not None and process.cpu_s is not None:
                used += max(0.0, process.cpu_s - start)
    span = window[-1][0] - window[0][0]
    return round(used / span / cpus * 100, 1) if span > 0 else None


def usage(window: Sequence[tuple[float, Sample]], *, cpus: int) -> Usage:
    """Peak memory and mean CPU of the server's processes and of Ollama's.

    Args:
        window: ``(instant in seconds, sample)``, oldest first.
        cpus: Logical processors of the machine.
    """
    return Usage(
        server_peak_mb=_peak_mb(window, ollama=False),
        ollama_peak_mb=_peak_mb(window, ollama=True),
        server_cpu_percent=_cpu_percent(window, ollama=False, cpus=cpus),
        ollama_cpu_percent=_cpu_percent(window, ollama=True, cpus=cpus),
    )


def recommended_concurrency(levels: Sequence[LevelResult]) -> int:
    """Twice the largest level up to which every level passed, never under 8.

    It stops at the first level that fails: a larger one that passed afterwards is luck, not room.
    """
    ordered = sorted(levels, key=lambda level: level.at_once)
    passed = itertools.takewhile(lambda level: level.passed, ordered)
    return max(MIN_LIMIT, 2 * max((level.at_once for level in passed), default=0))


def refuse_scratch_database(database: Path) -> None:
    """Refuse a run unless *database* is outside ``data/`` and some process has it open.

    Nothing is opened. It cannot tell that the process holding it is the server being measured.

    Raises:
        BudgetError: If it is under the repository's ``data/`` or in its root, or no ``-wal``
            file is beside it.
    """
    reason = folder_refusal(database.parent, database)
    if reason is not None:
        raise BudgetError(f"that scratch database is not accepted: {reason}")
    if not database.with_name(f"{database.name}-wal").exists():
        raise BudgetError(
            "the scratch database is not open: no -wal file beside it. Start the server with "
            "BRAIN_DB_PATH set to it"
        )


def checked_wav(audio: bytes) -> bytes:
    """Return *audio* if it is WAV · 16000 Hz · mono · int16 within the server's longest turn.

    Raises:
        AudioContractError: Otherwise.
    """
    validate_wav_contract(audio, max_duration_s=settings.max_audio_duration_s)
    return audio


async def spoken_question() -> bytes:
    """The question, spoken by the product's synthesizer (it resamples to 16 kHz itself).

    Returns:
        WAV bytes, 16000 Hz, mono, int16.

    Raises:
        TTSError: If Piper cannot synthesize.
        AudioContractError: If what it gave is outside the contract.
    """
    encoded, _ = await tts.synthesize(QUESTION)
    return checked_wav(base64.b64decode(encoded))


def _wav_seconds(audio: bytes) -> float:
    """The length of a contract WAV (16000 Hz, mono, int16), in seconds."""
    with wave.open(io.BytesIO(audio), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


async def _turn(client: httpx.AsyncClient, audio: bytes) -> Turn:
    """Post the question (WAV · 16000 Hz · mono · int16) with no frame."""
    started = perf_counter()
    ended = False  # true only when the model answered
    try:
        response = await client.post(
            "/transcribe",
            files={"audio": ("question.wav", audio, "audio/wav")},
            timeout=_TURN_TIMEOUT_S,
        )
    except httpx.TimeoutException:
        status = "timeout"
    except httpx.HTTPError:
        status = "no answer"
    else:
        status = str(response.status_code)
        if response.status_code == HTTPStatus.SERVICE_UNAVAILABLE:
            status = "503 refused"  # over the concurrency limit: Uvicorn answers this
        elif response.status_code == HTTPStatus.OK:
            reply = response.json().get("llm_response")
            if reply == settings.llm_fallback_phrase:
                status = "200 fallback"  # the model did not answer: the server's apology
            elif reply == UNCLEAR_SPEECH_PHRASE:
                status = "200 unclear"  # the question was not understood: no model at all
            else:
                ended = True
    return Turn(status=status, ended=ended, seconds=perf_counter() - started)


async def _health(client: httpx.AsyncClient) -> tuple[float, bool]:
    started = perf_counter()
    try:
        response = await client.get("/health", timeout=_HEALTH_TIMEOUT_S)
        answered = response.status_code == HTTPStatus.OK
    except httpx.HTTPError:
        answered = False
    return perf_counter() - started, answered


async def _watch_health(
    client: httpx.AsyncClient, done: asyncio.Event, every_s: float
) -> list[tuple[float, bool]]:
    polls: list[tuple[float, bool]] = []
    while True:
        seconds, answered = await _health(client)
        polls.append((seconds, answered))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(done.wait(), max(0.0, every_s - seconds))
        if done.is_set():
            return polls


class _Recorder:
    """Keeps every sample with its instant while the turns run."""

    def __init__(self, stream: AsyncGenerator[Sample]) -> None:
        self.samples: list[tuple[float, Sample]] = []
        self._stream = stream
        self._fresh = asyncio.Event()
        self._task = asyncio.create_task(self._record())

    async def _record(self) -> None:
        async for sample in self._stream:
            self.samples.append((monotonic(), sample))
            self._fresh.set()

    async def next_sample(self) -> Sample:
        """Wait for a sample taken from now on.

        Raises:
            BudgetError: If none arrives.
        """
        self._fresh.clear()
        waiting = asyncio.create_task(self._fresh.wait())
        done, _ = await asyncio.wait(
            {waiting, self._task}, timeout=_SAMPLE_WAIT_S, return_when=asyncio.FIRST_COMPLETED
        )
        if waiting not in done:
            waiting.cancel()
            if self._task in done:
                self._task.result()  # its own error, when it has one
            raise BudgetError("no sample of the processes")
        return self.samples[-1][1]

    async def close(self) -> None:
        """Stop sampling and close the sampler."""
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, BudgetError):
            await self._task
        await self._stream.aclose()


async def _level(
    client: httpx.AsyncClient,
    audio: bytes,
    recorder: _Recorder,
    at_once: int,
    health_interval_s: float,
) -> LevelResult:
    """*at_once* turns together, ``/health`` read meanwhile."""
    first = len(recorder.samples) - 1  # the last sample before the turns
    done = asyncio.Event()
    posted = asyncio.gather(*(_turn(client, audio) for _ in range(at_once)))
    watching = asyncio.create_task(_watch_health(client, done, health_interval_s))
    try:
        turns = await posted
    finally:
        done.set()
    polls = await watching
    await recorder.next_sample()
    latencies = [turn.seconds for turn in turns if turn.ended]
    result = LevelResult(
        at_once=at_once,
        statuses=dict(Counter(turn.status for turn in turns)),
        ended=len(latencies),
        p50_s=percentile(latencies, 0.5) if latencies else None,
        p95_s=percentile(latencies, 0.95) if latencies else None,
        health_slowest_s=round(max(seconds for seconds, _ in polls), 2),
        health_missed=sum(not answered for _, answered in polls),
        usage=usage(recorder.samples[first:], cpus=os.cpu_count() or 1),
    )
    logger.info("%s", _row(result))
    return result


async def run_budget(
    pid: int,
    *,
    url: str,
    sampler: Sampler = powershell_samples,
    question: Callable[[], Awaitable[bytes]] = spoken_question,
    transport: httpx.AsyncBaseTransport | None = None,
    health_interval_s: float = _HEALTH_EVERY_S,
) -> Budget:
    """Measure the server that already runs as *pid* and answers at *url*.

    Args:
        pid: The server's process, or the command that started it: its children count.
        url: The server's address.
        sampler: Where the process samples come from.
        question: Gives the WAV to post: 16000 Hz, mono, int16.
        transport: A test's stand-in for the network.
        health_interval_s: Seconds between two reads of ``/health``.

    Returns:
        The measurement; if it cannot go on after a level was measured, those levels, with
        ``stopped`` set.

    Raises:
        BudgetError: If the process is not alive, the server does not answer, the question cannot
            be spoken or the first turn gets no answer from the model.
    """
    recorder = _Recorder(sampler(pid))
    levels: list[LevelResult] = []
    stopped: str | None = None
    try:
        if all(process.pid != pid for process in await recorder.next_sample()):
            raise BudgetError(f"process {pid} is not alive: start the server first")
        async with httpx.AsyncClient(base_url=url, transport=transport, trust_env=False) as client:
            if not (await _health(client))[1]:
                raise BudgetError("the server does not answer /health")
            try:
                audio = await question()
            except (TTSError, AudioContractError) as exc:
                raise BudgetError(
                    f"the question could not be spoken ({type(exc).__name__})"
                ) from exc
            warm = await _turn(client, audio)  # unmeasured: it loads what the first turn loads
            if not warm.ended:
                raise BudgetError(f"the first turn did not end well: {warm.status}")
            for at_once in LEVELS:
                levels.append(await _level(client, audio, recorder, at_once, health_interval_s))
    except BudgetError as exc:
        if not levels:
            raise
        stopped = str(exc)
    finally:
        await recorder.close()
    runner_seen = any(
        process.name.lower().startswith(_RUNNER_PREFIXES)
        for _, sample in recorder.samples
        for process in sample
    )
    return Budget(
        levels=tuple(levels),
        question_s=_wav_seconds(audio),
        runner_seen=runner_seen,
        stopped=stopped,
    )


def _number(value: float | None, digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _row(level: LevelResult) -> str:
    statuses = ", ".join(f"{status}: {count}" for status, count in sorted(level.statuses.items()))
    used = level.usage
    return (
        f"| {level.at_once} | {level.ended} of {level.at_once} | {statuses} | "
        f"{_number(level.p50_s)} | {_number(level.p95_s)} | {level.health_slowest_s:.2f} | "
        f"{level.health_missed} | {_number(used.server_peak_mb, 0)} | "
        f"{_number(used.ollama_peak_mb, 0)} | {_number(used.server_cpu_percent, 0)} | "
        f"{_number(used.ollama_cpu_percent, 0)} |"
    )


def render(budget: Budget) -> str:
    """The report: counts, times and sizes; no path and no address."""
    configured = f"Configured here: {settings.uvicorn_limit_concurrency}."
    if budget.stopped is None:
        recommendation = (
            f"Recommended UVICORN_LIMIT_CONCURRENCY: {recommended_concurrency(budget.levels)} "
            f"(twice the largest number at a time up to which every turn got the model's answer "
            f"and /health answered within {HEALTH_LIMIT_S:.0f} s, stopping at the first level "
            f"that failed; never under {MIN_LIMIT}). {configured}"
        )
        incomplete: list[str] = []
    else:
        recommendation = (
            "Recommended UVICORN_LIMIT_CONCURRENCY: not given, the measurement is incomplete. "
            f"{configured}"
        )
        incomplete = [f"**INCOMPLETE:** {budget.stopped}; only the levels below were measured.", ""]
    no_runner = (
        []
        if budget.runner_seen
        else [
            "- **No model runner seen:** no `llama-server` process in any sample, so the Ollama "
            "columns may not include the model's memory and CPU."
        ]
    )
    lines = [
        "# Server budget: what the laptop has left (Plan 0097 Task 14)",
        "",
        f"Run on {datetime.now(UTC):%Y-%m-%d %H:%M} UTC with `just server-budget`, against a "
        "server somebody else started. The scratch database given with `--scratch-db` was "
        "outside the data folder and open (a `-wal` beside it); this script cannot tell that "
        "the server at `--pid` is the one that has it.",
        "",
        f"- code_commit: {code_commit()}",
        f"- LLM: {settings.ollama_model}; STT: {settings.whisper_model}; "
        f"logical processors: {os.cpu_count()}",
        "",
        f"One invented ordinary question, spoken by the product's synthesizer "
        f"({budget.question_s:.1f} s, WAV 16000 Hz mono int16), posted to `POST /transcribe` with "
        "no frame after one unmeasured turn; `/health` read once a second.",
        "",
        *incomplete,
        "| At once | Turns ended | Statuses | p50 s | p95 s | Slowest /health s | /health missed | "
        "Server peak MB | Ollama peak MB | Server CPU % | Ollama CPU % |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
        *(_row(level) for level in budget.levels),
        "",
        recommendation,
        "",
        "- **Turns ended, p50 and p95:** only turns the model answered.",
        "- **200 fallback, 200 unclear:** HTTP 200 with the server's apology, or with its request "
        "to say it again: the model did not answer, so the turn did not end.",
        "- **Memory:** working set, summed over the server's process tree; Ollama's is every "
        "`ollama*` and `llama-server` process (any other `llama-server` on the machine would be "
        "counted too).",
        "- **CPU:** share of the whole machine, between the samples around each level.",
        *no_runner,
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Measure, print and write the report.

    Returns:
        0 when it was measured, 2 when it could not be, or only in part (that part is written).
    """
    parser = argparse.ArgumentParser(description="The server's budget (Plan 0097 Task 14).")
    parser.add_argument(
        "--pid", type=int, required=True, help="the running server's process id (or its parent's)"
    )
    parser.add_argument(
        "--scratch-db",
        type=Path,
        required=True,
        help="the BRAIN_DB_PATH the server runs on, outside the repository",
    )
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("server").setLevel(logging.WARNING)  # the voice's path is logged at INFO
    if args.out.exists():
        logger.error("the report exists and is never overwritten: give another --out")
        return 2
    try:
        refuse_scratch_database(args.scratch_db)
        budget = asyncio.run(run_budget(args.pid, url=args.url))
    except BudgetError as exc:
        logger.error("%s", exc)
        return 2
    report = render(budget)
    write_report(args.out, report)
    sys.stdout.write(report)
    if budget.stopped is not None:
        logger.error("the measurement is incomplete: %s", budget.stopped)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
