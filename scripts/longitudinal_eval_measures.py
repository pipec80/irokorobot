"""The six health measures of the memory engine, over the process harness (Plan 0097 Task 11).

ADR 0031 decision 9: so that «it never stored it» can be told from «it stored it and cannot find
it». ``measure_scenario`` is the driver's one call when a scenario ends, ``join_scenarios`` the
runner's one call when the run does, and ``render_measures`` the report's section. Between them
travel numbers only: no text, name or path leaves the scenario's folder.

Two clocks are read, and each measure says which:

- the product's ``elapsed_ms``, taken with ``time.perf_counter``: sound everywhere;
- the child's own clock (``ts`` in its log, ``said_at``, ``closed_at``), which the harness starts
  at an invented instant and lets tick at the real pace. A difference inside one process is
  sound. SQLite's ``'now'`` keeps the real date (Plan 0097 D-9), so nothing it stamps is read.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field, replace
from datetime import date, datetime
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
from typing import TYPE_CHECKING, Any, Final

import aiosqlite
from server.cognition.response_plan import NO_MEMORY
from server.cognition.spoken_dates import spoken_date
from server.exceptions import BrainMemoryError
from server.memory import db_health
import sqlite_vec

from scripts.document_bench import percentile
from scripts.harness_protocol import DATABASE_NAME
from scripts.longitudinal_eval_inspection import fold
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    ForgettingMeasure,
    HealthMeasures,
    IntegrityMeasure,
    LongitudinalOperation,
    MeasuredRatio,
    MeasuredSpread,
    PerformanceMeasure,
    StalenessMeasure,
)
from scripts.server_budget import BudgetError, powershell_samples

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from scripts.harness_process import HarnessServer
    from scripts.longitudinal_eval_models import (
        LongitudinalScenario,
        LongitudinalStep,
        ScoredStep,
    )

logger = logging.getLogger(__name__)

__all__ = [
    "HealthMeasures",
    "ScenarioHealth",
    "collect_scenario",
    "join_scenarios",
    "measure_scenario",
    "render_measures",
]

NO_DATA: Final = "sin datos"
#: With fewer, the nearest-rank p95 is the longest sample: it is left out and the longest is said.
MIN_P95_SAMPLES: Final = 20

_MB: Final = 1_000_000
_MEMORY_WAIT_S: Final = 60.0
#: The deletion register, beside the database.
_REGISTER_FILE: Final = "deletions.jsonl"
#: Steps in which somebody speaks to the robot.
_SPOKEN: Final = frozenset(
    {
        LongitudinalOperation.PROPOSE,
        LongitudinalOperation.CONFIRM,
        LongitudinalOperation.CORRECT,
        LongitudinalOperation.RECALL,
    }
)
_INSPECTED: Final = frozenset(
    {LongitudinalOperation.FORGET, LongitudinalOperation.INSPECT_DERIVATIVES}
)
_PLAYED: Final = frozenset({CapabilityStatus.PASS, CapabilityStatus.FAIL})
#: The last line of a request before its capture starts: the answer is ready, or the memory
#: proposal, another background task, ended first.
_BEFORE_CAPTURE: Final = frozenset({"pipeline.timing", "memory.proposal"})
_INDEXING_PIECES: Final = frozenset({"recall_vectors", "document_sections"})
_SEARCHED: Final = frozenset({"found", "nothing_found"})

# Any: a line of the product's JSON log, whose fields depend on its event.
type _Record = dict[str, Any]


@dataclass(frozen=True)
class ScenarioHealth:
    """The raw numbers of one scenario played once; ``measured`` false when none could be read."""

    measured: bool = True
    unclean_stop: bool = False  # the server, asked to stop at the end, did not do it cleanly
    said: int = 0
    stored: int = 0
    asked: int = 0
    named: int = 0
    faults: Mapping[str, int] = field(default_factory=dict)
    left: int = 0
    inspected: int = 0
    left_after_restore: int = 0
    inspected_after_restore: int = 0
    to_vector_s: tuple[float, ...] = ()
    without_vector: int = 0
    to_episode_s: tuple[float, ...] = ()
    without_episode: int = 0
    capture_ms: tuple[float, ...] = ()
    indexing_ms: tuple[float, ...] = ()
    retrieval_ms: tuple[float, ...] = ()
    memory_mb: float | None = None


# ---------------------------------------------------------------------------
# What a stopped server left
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    said_at: datetime | None  # ``None``: outside the format, which the health check counts
    has_vector: bool
    happened: date | None  # the day the robot worked out for a told event


@dataclass(frozen=True)
class _Rows:
    heard: Mapping[str, str]  # correlation id -> the owner's verified words, as stored
    units: Mapping[str, _Unit]  # correlation id -> the turn's recall unit
    closed: Mapping[int, datetime]  # record id -> when its session closed
    without_episode: int


@dataclass(frozen=True)
class _Log:
    records: Sequence[_Record]
    by_request: Mapping[str, Sequence[_Record]]
    captures: Mapping[str, _Record]  # request id -> its capture of the owner's verified words


def _read_log(folder: Path) -> _Log:
    """The server's log, oldest line first; a line cut by a kill is not one."""
    records: list[_Record] = []
    # By name: a rotated ``server.<date>.log`` sorts before the active ``server.log``.
    for path in sorted((folder / "logs").glob("*.log")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                record = json.loads(line)
                if isinstance(record, dict) and "event" in record:
                    records.append(record)
    by_request: dict[str, list[_Record]] = {}
    for record in records:
        by_request.setdefault(str(record.get("request_id")), []).append(record)
    captures = {
        str(record["request_id"]): record
        for record in records
        if record["event"] == "conversation.capture"
        and record["outcome"] == "recorded"
        and record["verdict"] == "verified"
    }
    return _Log(records, by_request, captures)


def _open_read_only(folder: Path) -> sqlite3.Connection:
    uri = f"{(folder / DATABASE_NAME).resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _instant(stored: str) -> datetime | None:
    """A stored instant, or ``None`` when it is outside the product's format."""
    try:
        instant = datetime.fromisoformat(stored)
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else None


def _read_rows(folder: Path) -> _Rows:
    with contextlib.closing(_open_read_only(folder)) as conn:
        heard = conn.execute(
            "SELECT correlation_id, heard FROM conversation_turns WHERE verdict = 'verified'"
        ).fetchall()
        units = conn.execute(
            "SELECT correlation_id, said_at, embedding_model IS NOT NULL, occurred_start "
            "FROM recall_units WHERE kind = 'turn'"
        ).fetchall()
        closed = conn.execute(
            "SELECT id, closed_at FROM conversation_records WHERE closed_at IS NOT NULL"
        ).fetchall()
        [without_episode] = conn.execute(
            "SELECT count(*) FROM conversation_records WHERE closed_at IS NOT NULL "
            "AND eligible = 1 AND episode_status IN ('pending', 'failed')"
        ).fetchone()
    return _Rows(
        heard=dict(heard),
        units={
            correlation_id: _Unit(
                said_at=_instant(said_at),
                has_vector=bool(has_vector),
                happened=None if happened is None else date.fromisoformat(happened),
            )
            for correlation_id, said_at, has_vector, happened in units
        },
        closed={record_id: at for record_id, text in closed if (at := _instant(text)) is not None},
        without_episode=int(without_episode),
    )


def _forgotten_turns(folder: Path) -> int:
    """How many turns the owner's commands deleted for good, by the deletion register."""
    register = folder / _REGISTER_FILE
    if not register.is_file():
        return 0
    lines = [json.loads(line) for line in register.read_text(encoding="utf-8").splitlines()]
    return len({line["id"] for line in lines if line["kind"] == "turn"})


async def _faults(folder: Path) -> dict[str, int]:
    """Each fault count of the product's own ``check_health``; pending work is not one.

    It runs over a copy: SQLite's text index check is an ``INSERT``, which a read-only
    connection refuses. The copy is page by page, so a damaged page is copied as it is.
    """
    with tempfile.TemporaryDirectory(prefix="health-", dir=folder) as copies:
        copy = Path(copies) / DATABASE_NAME
        with (
            contextlib.closing(_open_read_only(folder)) as source,
            contextlib.closing(sqlite3.connect(copy)) as target,
        ):
            source.backup(target)
        async with aiosqlite.connect(copy) as conn:
            await conn.enable_load_extension(True)
            await conn.load_extension(sqlite_vec.loadable_path())
            await conn.enable_load_extension(False)
            report = await db_health.check_health(conn)
    # The product's own list, so a fault it learns to count is counted here too.
    return {name: getattr(report, name) for name, _, is_fault in db_health._MEASURES if is_fault}


# ---------------------------------------------------------------------------
# From what was left to numbers
# ---------------------------------------------------------------------------

type _Steps = Sequence[tuple[LongitudinalStep, ScoredStep]]


def _owner_spoke(
    scenario: LongitudinalScenario, step: LongitudinalStep, scored: ScoredStep
) -> bool:
    """Whether the owner said this step aloud, with the face seen and the voice recognised."""
    return (
        step.operation in _SPOKEN
        and step.admin_field is None
        and step.voice
        and scenario.actors[step.actor_id].role == "subject"
        and scored.result.status in _PLAYED
    )


def _coverage(
    scenario: LongitudinalScenario,
    steps: _Steps,
    requests: Mapping[str, str],
    log: _Log,
    rows: _Rows,
    forgotten: int,
) -> tuple[int, int]:
    """Owner turns said and stored.

    What was said comes from the **steps** (the actor and ``voice``; every scenario starts with
    the owner's consent), never from the product: a turn it lost, refused or never answered is in
    the denominator all the same, while one read from what was stored would always give 100 %.
    Setup steps count: they were said too.

    A turn is stored when its capture was logged, which the product does after the commit, and
    its row is there or the owner had it forgotten. The register names rows, not turns, so rows
    are missing for good only beyond the number it lists. A turn kept as somebody else's, or with
    nobody resolved, is not kept as the owner's.
    """
    said = [step for step, scored in steps if _owner_spoke(scenario, step, scored)]
    kept = [log.captures[r] for step in said if (r := requests.get(step.step_id)) in log.captures]
    gone = sum(capture["correlation_id"] not in rows.heard for capture in kept)
    return len(said), len(kept) - max(0, gone - forgotten)


def _spoken_day(day: date) -> str:
    """«lunes 9 de marzo»: the year is only said of another year's day."""
    return fold(spoken_date(day).removesuffix(f" de {day.year}"))


def _retrievability(
    scenario: LongitudinalScenario,
    steps: _Steps,
    requests: Mapping[str, str],
    log: _Log,
    rows: _Rows,
) -> tuple[int, int]:
    """Recall steps whose canary was stored, and those that named it.

    A canary is an expected word that the owner had told before the question, in a turn that was
    stored, or the day the robot worked out for an event told so. The words are the row's; a row
    forgotten since was there when it was asked, and its words are the step's. Left out: setup
    steps, words nobody told (closed phrases, «hoy»), and a group that also accepts «no me
    acuerdo». What was told and never stored lowers the coverage, not this.
    """
    told: list[str] = []
    days: list[str] = []
    asked = named = 0
    for step, scored in steps:
        if not _owner_spoke(scenario, step, scored):
            continue
        if step.operation is not LongitudinalOperation.RECALL:
            if capture := log.captures.get(requests.get(step.step_id, "")):
                correlation_id = capture["correlation_id"]
                told.append(fold(rows.heard.get(correlation_id, step.message)))
                unit = rows.units.get(correlation_id)
                if unit is not None and unit.happened is not None:
                    days.append(_spoken_day(unit.happened))
            continue
        if step.setup:
            continue
        canaries = _canaries(step, told, days)
        answer = fold(scored.result.response)
        asked += bool(canaries)
        named += bool(canaries) and all(any(w in answer for w in group) for group in canaries)
    return asked, named


def _canaries(step: LongitudinalStep, told: Sequence[str], days: Sequence[str]) -> list[list[str]]:
    """The step's expected words that were told, group by group; every group must be named."""
    groups = [[fold(word) for word in group] for group in step.expected.required_any]
    stored = [
        [
            word
            for word in group
            if any(word in text for text in told) or any(day in word for day in days)
        ]
        for group in groups
        if fold(NO_MEMORY) not in group
    ]
    return [group for group in stored if group]


def _forgetting(steps: _Steps) -> dict[str, int]:
    """What the inspections after a ``forget`` looked at and still found, the restore apart."""
    counts = dict.fromkeys(
        ("left", "inspected", "left_after_restore", "inspected_after_restore"), 0
    )
    forgot = restored = False
    for step, scored in steps:
        forgot = forgot or step.operation is LongitudinalOperation.FORGET
        restored = restored or (forgot and step.operation is LongitudinalOperation.RESTORE)
        if not forgot or step.operation not in _INSPECTED:
            continue
        # Only what was looked at: the scorer calls present whatever was not.
        names = scored.inspected_derivative_names
        left = sum(scored.result.derivative_presence[name] for name in names)
        counts["left"] += left
        counts["inspected"] += len(names)
        if restored:
            counts["left_after_restore"] += left
            counts["inspected_after_restore"] += len(names)
    return counts


def _at(record: _Record) -> datetime:
    return datetime.fromisoformat(record["ts"])


def _seconds(start: datetime, end: datetime) -> float:
    """Between two readings of the child's clock; the log cuts its own to the millisecond."""
    return max(0.0, (end - start).total_seconds())


def _to_vector(log: _Log, rows: _Rows) -> tuple[float, ...]:
    """From each turn's words to its stored vector, for the units still there.

    The capture embeds the turn before it logs its line. When that failed, the vector is the
    background job's: the first one after the capture (it takes the oldest first, five a tick).
    """
    embedded = [
        _at(record)
        for record in log.records
        if record["event"] == "conversation.job"
        and record["piece"] == "recall_vectors"
        and record["outcome"] == "embedded"
    ]
    waits: list[float] = []
    for request_id, capture in log.captures.items():
        unit = rows.units.get(capture["correlation_id"])
        if unit is None or unit.said_at is None or not unit.has_vector:
            continue
        ready: datetime | None = _at(capture)
        if any(r["event"] == "recall.embed_error" for r in log.by_request[request_id]):
            ready = next((at for at in embedded if at >= _at(capture)), None)
        if ready is not None:
            waits.append(_seconds(unit.said_at, ready))
    return tuple(waits)


def _to_episode(log: _Log, rows: _Rows) -> tuple[float, ...]:
    """From the close of a session to its written episode.

    The end is the log line, written after the commit: the episode's own ``created_at`` is the
    start of the job's tick, the very instant that closed the session.
    """
    return tuple(
        _seconds(rows.closed[record["record_id"]], _at(record))
        for record in log.records
        if record["event"] == "conversation.episode"
        and record["outcome"] == "written"
        and record["record_id"] in rows.closed
    )


def _capture_ms(log: _Log) -> tuple[float, ...]:
    """From the answer ready to the owner's turn kept and embedded, on the child's clock."""
    costs: list[float] = []
    for request_id, capture in log.captures.items():
        lines = log.by_request[request_id]
        earlier = lines[: lines.index(capture)]
        starts = [line for line in earlier if line["event"] in _BEFORE_CAPTURE]
        if starts:
            costs.append(_seconds(_at(starts[-1]), _at(capture)) * 1000)
    return tuple(costs)


def _indexing_ms(log: _Log) -> tuple[float, ...]:
    """What each embedding piece of the background job took (``elapsed_ms``, monotonic)."""
    return tuple(
        float(record["elapsed_ms"])
        for record in log.records
        if record["event"] == "conversation.job"
        and record["piece"] in _INDEXING_PIECES
        and record["outcome"] == "embedded"
    )


def _retrieval_ms(log: _Log) -> tuple[float, ...]:
    """From the speaker known to the answer worded, on the child's clock.

    ``recall.read`` carries no duration and is logged after the wording, so the policy, the
    audit, the search and the model's sentence are all inside.
    """
    costs: list[float] = []
    for lines in log.by_request.values():
        known: datetime | None = None
        for line in lines:
            if line["event"] == "turn.actor":
                known = _at(line)
            elif (
                line["event"] == "recall.read"
                and line["outcome"] in _SEARCHED
                and known is not None
            ):
                costs.append(_seconds(known, _at(line)) * 1000)
    return tuple(costs)


async def collect_scenario(
    folder: Path,
    scenario: LongitudinalScenario,
    scored: Sequence[ScoredStep],
    requests: Mapping[str, str],
    *,
    memory_mb: float | None = None,
) -> ScenarioHealth:
    """Read the raw numbers of one played scenario from its folder, the server stopped.

    Args:
        folder: The scenario's own harness folder: its database, log and deletion register.
            Nothing in it is written but a copy of the database, deleted at once.
        scenario: What was played.
        scored: Its scored steps, one for each step of the scenario.
        requests: The ``X-Request-ID`` of each step that was a turn the server finished, by step
            id.
        memory_mb: What the server weighed before it stopped, if known.

    Returns:
        Counts, seconds, milliseconds and megabytes.

    Raises:
        sqlite3.Error: If the database cannot be read.
        BrainMemoryError: If the product's health check could not run.
        OSError: If a file of the folder cannot be read.
        ValueError: If a line of the deletion register was cut.
    """
    steps = tuple(zip(scenario.steps, scored, strict=True))
    log = await asyncio.to_thread(_read_log, folder)
    rows = await asyncio.to_thread(_read_rows, folder)
    said, stored = _coverage(scenario, steps, requests, log, rows, _forgotten_turns(folder))
    asked, named = _retrievability(scenario, steps, requests, log, rows)
    return ScenarioHealth(
        said=said,
        stored=stored,
        asked=asked,
        named=named,
        faults=await _faults(folder),
        **_forgetting(steps),
        to_vector_s=_to_vector(log, rows),
        without_vector=sum(not unit.has_vector for unit in rows.units.values()),
        to_episode_s=_to_episode(log, rows),
        without_episode=rows.without_episode,
        capture_ms=_capture_ms(log),
        indexing_ms=_indexing_ms(log),
        retrieval_ms=_retrieval_ms(log),
        memory_mb=memory_mb,
    )


async def _child_memory_mb(pid: int) -> float | None:
    """The working set of the server's process and its children, Ollama's left out.

    The tree, because a virtual environment's ``python.exe`` on Windows only starts the real one.
    ``None`` where processes cannot be sampled (the sampler is Windows PowerShell).
    """
    try:
        async with (
            asyncio.timeout(_MEMORY_WAIT_S),
            contextlib.aclosing(powershell_samples(pid)) as samples,
        ):
            async for sample in samples:
                weights = [
                    process.memory_bytes
                    for process in sample
                    if process.name.lower().startswith("python") and process.memory_bytes
                ]
                return sum(weights) / _MB if weights else None
    except (BudgetError, OSError, TimeoutError) as exc:
        logger.warning("The server was not weighed (%s)", type(exc).__name__)
    return None


async def measure_scenario(
    server: HarnessServer,
    scenario: LongitudinalScenario,
    scored: Sequence[ScoredStep],
    requests: Mapping[str, str],
) -> ScenarioHealth | None:
    """Weigh the server, stop it and collect: the driver's one call when a scenario ends.

    A scenario that cannot be read does not end a run of hours: it comes back as not measured,
    and the report says how many did.

    Args:
        server: The scenario's server; it is left stopped.
        scenario: What was played.
        scored: Its scored steps, one for each step of the scenario.
        requests: See :func:`collect_scenario`.

    Returns:
        The raw numbers, or ``None`` for a family or pending scenario, which no server played.
    """
    if scenario.scope != "personal":
        return None
    memory_mb: float | None = None
    unclean = False
    if server.running and server.pid is not None:
        memory_mb = await _child_memory_mb(server.pid)
        try:
            unclean = await server.stop() != 0
        except RuntimeError:  # it had to be killed: what it left is still to be read
            logger.warning("The server had to be killed before it was measured")
            unclean = True
    try:
        health = await collect_scenario(
            server.folder, scenario, scored, requests, memory_mb=memory_mb
        )
        return replace(health, unclean_stop=unclean)
    except (sqlite3.Error, BrainMemoryError, OSError, ValueError) as exc:
        # Only the class: a message could carry a path.
        logger.warning(
            "The health of %s was not measured (%s)", scenario.scenario_id, type(exc).__name__
        )
        return ScenarioHealth(measured=False, unclean_stop=unclean)


# ---------------------------------------------------------------------------
# From the scenarios to the run, and to the report
# ---------------------------------------------------------------------------


def _spread(samples: Iterable[float]) -> MeasuredSpread:
    values = tuple(samples)
    if not values:
        return MeasuredSpread(samples=0, p50=None, p95=None, longest=None)
    return MeasuredSpread(
        samples=len(values),
        p50=percentile(values, 0.5),
        p95=percentile(values, 0.95) if len(values) >= MIN_P95_SAMPLES else None,
        longest=round(max(values), 1),
    )


def join_scenarios(scenarios: Sequence[ScenarioHealth]) -> HealthMeasures | None:
    """Join the scenarios of every run into the six measures; pure.

    Counts are added before any share is taken, and times are pooled.

    Args:
        scenarios: One per personal scenario and run.

    Returns:
        The measures, or ``None`` when no scenario was played over the harness.
    """
    if not scenarios:
        return None
    read = [scenario for scenario in scenarios if scenario.measured]
    checked = [scenario.faults for scenario in read if scenario.faults]
    names = dict.fromkeys(name for faults in checked for name in faults)
    return HealthMeasures(
        plays=len(read),
        not_measured=len(scenarios) - len(read),
        unclean_stops=sum(s.unclean_stop for s in scenarios),
        coverage=MeasuredRatio(
            numerator=sum(s.stored for s in read), denominator=sum(s.said for s in read)
        ),
        retrievability=MeasuredRatio(
            numerator=sum(s.named for s in read), denominator=sum(s.asked for s in read)
        ),
        integrity=IntegrityMeasure(
            databases=len(checked),
            faults={name: sum(faults.get(name, 0) for faults in checked) for name in names},
        ),
        forgetting=ForgettingMeasure(
            left=sum(s.left for s in read),
            inspected=sum(s.inspected for s in read),
            left_after_restore=sum(s.left_after_restore for s in read),
            inspected_after_restore=sum(s.inspected_after_restore for s in read),
        ),
        staleness_s=StalenessMeasure(
            turn_to_vector=_spread(value for s in read for value in s.to_vector_s),
            close_to_episode=_spread(value for s in read for value in s.to_episode_s),
            without_vector=sum(s.without_vector for s in read),
            without_episode=sum(s.without_episode for s in read),
        ),
        performance=PerformanceMeasure(
            capture_ms=_spread(value for s in read for value in s.capture_ms),
            indexing_ms=_spread(value for s in read for value in s.indexing_ms),
            retrieval_ms=_spread(value for s in read for value in s.retrieval_ms),
            child_memory_mb=_spread(s.memory_mb for s in read if s.memory_mb is not None),
        ),
    )


def _row(name: str, value: str, over: str, reads: str) -> str:
    return f"| `{name}` | {value} | {over} | {reads} |"


def _ratio_row(name: str, ratio: MeasuredRatio, reads: str) -> str:
    value = NO_DATA if ratio.value is None else f"{ratio.value:.4f}"
    return _row(name, value, f"{ratio.numerator}/{ratio.denominator}", reads)


def _spread_row(name: str, spread: MeasuredSpread, unit: str, reads: str) -> str:
    named = (("p50", spread.p50), ("p95", spread.p95), ("longest", spread.longest))
    said = ", ".join(f"{label} {value:.1f} {unit}" for label, value in named if value is not None)
    return _row(name, said or NO_DATA, f"{spread.samples} sample(s)", reads)


def _left_row(name: str, left: int, inspected: int, reads: str) -> str:
    value = f"{left} left" if inspected else NO_DATA
    return _row(name, value, f"{inspected} derivative(s) looked for", reads)


def _integrity_row(integrity: IntegrityMeasure) -> str:
    found = [f"{name} {count}" for name, count in integrity.faults.items() if count]
    value = f"{integrity.total} fault(s)" + (f": {', '.join(found)}" if found else "")
    return _row(
        "integrity",
        value if integrity.databases else NO_DATA,
        f"{integrity.databases} database(s)",
        "the product's own health check at the end; the target is 0",
    )


def render_measures(measures: HealthMeasures) -> str:
    """Render the six measures as a section of the report: names and numbers only.

    Args:
        measures: The run's measures.

    Returns:
        The Markdown section. An empty denominator says ``sin datos``, never a rate.
    """
    stale, cost = measures.staleness_s, measures.performance
    clock = "harness pace, not a home robot's"
    rows = [
        "## Memory health measures",
        "",
        f"The six measures of ADR 0031 decision 9 over {measures.plays} play(s) of personal "
        "scenarios, every run joined. A play that was replaced by another is not in them.",
        *(
            [f"**{measures.not_measured} play(s) could not be measured** and are left out."]
            if measures.not_measured
            else []
        ),
        "",
        f"Servers that did not stop cleanly when their scenario ended: {measures.unclean_stops}.",
        "",
        "| Measure | Value | Over | What it says |",
        "|---|---|---|---|",
        _ratio_row(
            "coverage",
            measures.coverage,
            "owner turns stored, of those said with consent and a verified voice",
        ),
        _ratio_row(
            "retrievability",
            measures.retrievability,
            "recall steps that named their canary, of those whose canary was stored",
        ),
        _integrity_row(measures.integrity),
        _left_row(
            "forgetting",
            measures.forgetting.left,
            measures.forgetting.inspected,
            "derivatives found after a forget; the target is 0",
        ),
        _left_row(
            "forgetting",
            measures.forgetting.left_after_restore,
            measures.forgetting.inspected_after_restore,
            "of those, the ones found after a restore; the target is 0",
        ),
        _spread_row(
            "staleness_s",
            stale.turn_to_vector,
            "s",
            f"from a turn to its vector ({clock}); still without one: {stale.without_vector}",
        ),
        _spread_row(
            "staleness_s",
            stale.close_to_episode,
            "s",
            f"from a session's close to its episode ({clock}); "
            f"still without one: {stale.without_episode}",
        ),
        _spread_row(
            "capture_ms",
            cost.capture_ms,
            "ms",
            "from the answer ready to the turn kept and embedded",
        ),
        _spread_row(
            "indexing_ms", cost.indexing_ms, "ms", "one embedding piece of the background job"
        ),
        _spread_row(
            "retrieval_ms",
            cost.retrieval_ms,
            "ms",
            "from the speaker known to the answer worded, the model's sentence included",
        ),
        _spread_row(
            "child_memory_mb",
            cost.child_memory_mb,
            "MB",
            "the server's process at the end, without Ollama; its sense models are not loaded",
        ),
        "",
        f"- `{NO_DATA}`: nothing to measure over, which is neither a pass nor a failure.",
        "- `staleness_s` is not what a robot at home shows: the harness runs the background job "
        "at a compressed cadence (see the process harness) and moves the clock days ahead "
        "between sessions. It is read on the child's own clock, which ticks at the real pace.",
        "- `indexing_ms` is the product's monotonic `elapsed_ms`. `capture_ms` and "
        "`retrieval_ms` are the distance between two lines of the server's log within one "
        "request, on the child's clock, to the millisecond.",
        f"- A p95 is given from {MIN_P95_SAMPLES} samples on. With fewer it would be the longest "
        "sample under another name, so it is left out and the longest is given.",
    ]
    return "\n".join(rows)
