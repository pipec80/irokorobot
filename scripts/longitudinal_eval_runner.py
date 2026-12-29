"""Safe orchestration for the longitudinal-memory eval (Plan 0046, Task 4).

This module owns the three pieces that touch the outside world -- and nothing
else:

* :func:`isolated_evaluation_database` -- an ``@asynccontextmanager`` that owns a
  migrated *temporary* SQLite database for the run and restores
  ``settings.brain_db_path`` unconditionally. It never accepts a ``--database``
  option and never imports or touches ``server.db._conn``.
* :func:`run_cli` -- dataset/config validation, a cheap provider preflight, the
  isolated run, scoring, aggregation, metadata collection and a non-overwriting
  report write. A dataset of version 4 is played by the process driver (a folder,
  database and server per scenario and run), the older ones in this process.
* the exit-code contract via
  ``scripts.longitudinal_eval_aggregation.determine_exit_code``.

Provider/network failure is a :class:`HarnessError` (exit ``2``), never cognitive
RED and never an invitation to a cloud fallback.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from functools import partial
from http import HTTPStatus
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import TYPE_CHECKING

import httpx
from server.settings import settings

from scripts.eval_longitudinal_memory import load_suite, validate_dataset_privacy
from scripts.longitudinal_eval_aggregation import (
    aggregate_results,
    determine_exit_code,
    staged_verdicts,
)
from scripts.longitudinal_eval_driver import CurrentRuntimeDriver
from scripts.longitudinal_eval_harness_facts import harness_facts, installation_models
from scripts.longitudinal_eval_measures import ScenarioHealth, join_scenarios
from scripts.longitudinal_eval_metadata import collect_run_metadata, sanitize_url
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    CliOptions,
    LongitudinalCategory,
    LongitudinalDriver,
    LongitudinalEvaluationResult,
    LongitudinalScenario,
    LongitudinalSuite,
)
from scripts.longitudinal_eval_process_driver import ProcessDriver, open_process_driver
from scripts.longitudinal_eval_report import render_report
from scripts.longitudinal_eval_scoring import score_step
from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from scripts.longitudinal_eval_models import DriverName, ScoredStep

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TEMP_DB_PREFIX = "iroko-cm0-"
_TEMP_DB_NAME = "brain.db"
_PREFLIGHT_TIMEOUT_S = 5.0
_GATING_RUNS = 3
_FIRST_PROCESS_VERSION = 4
_OUTPUT_DIR = _REPO_ROOT / "docs" / "evals"

type _DriverOpener = Callable[
    [LongitudinalScenario], AbstractAsyncContextManager[LongitudinalDriver]
]


class HarnessError(RuntimeError):
    """A harness/provider fault: the run cannot produce a valid baseline (exit 2)."""


# ---------------------------------------------------------------------------
# Database sandbox
# ---------------------------------------------------------------------------


def _prove_isolated(temp_path: Path, original: Path) -> None:
    """Prove the temp DB differs from the configured DB and is outside ``data/``."""
    repo_data = (_REPO_ROOT / "data").resolve()
    if temp_path == original:
        raise HarnessError("temporary database path equals the configured production path")
    if temp_path == repo_data or repo_data in temp_path.parents:
        raise HarnessError("temporary database path is inside the repository data/ directory")


@asynccontextmanager
async def isolated_evaluation_database() -> AsyncIterator[Path]:
    """Own a migrated temporary database and restore global settings.

    Captures ``settings.brain_db_path`` without opening it, refuses to run when a
    global connection is already open, migrates a fresh temporary ``brain.db``,
    yields its path, and on exit always closes the connection and restores the
    original setting -- chaining a cleanup failure with any body failure. The
    temporary directory then removes the ``.db`` / ``-wal`` / ``-shm`` files.

    Yields:
        The resolved path of the temporary database file.

    Raises:
        HarnessError: On a pre-open connection, a failed path proof, a migration
            error or a cleanup error.
    """
    original = settings.brain_db_path.resolve()
    if db.is_open():
        raise HarnessError("a global database connection is already open before the run")
    with TemporaryDirectory(prefix=_TEMP_DB_PREFIX) as tmp_dir:
        temp_path = (Path(tmp_dir) / _TEMP_DB_NAME).resolve()
        _prove_isolated(temp_path, original)
        settings.brain_db_path = temp_path
        try:
            await _open_temp_database()
            yield temp_path
        finally:
            try:
                await _close_temp_database()
            finally:
                settings.brain_db_path = original


async def _open_temp_database() -> None:
    try:
        await db.open_db()
        await db.run_migrations()
    except Exception as exc:  # any open/migration fault -> harness error
        raise HarnessError(f"temporary database setup failed: {type(exc).__name__}") from exc


async def _close_temp_database() -> None:
    try:
        await db.close_db()
    except Exception as exc:  # any close fault -> harness error
        raise HarnessError(f"temporary database cleanup failed: {type(exc).__name__}") from exc


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------


async def run_cli(options: CliOptions) -> int:
    """Run preflight, isolated evaluation and non-overwriting report output.

    Args:
        options: Parsed, validated CLI options.

    Returns:
        The process exit code (0 product PASS, 1 valid cognitive RED, 2 harness).
    """
    prepared = _validate_inputs(options)
    if prepared is None:
        return 2
    suite, selected = prepared
    if not await _preflight_ok():
        logger.error("provider preflight failed for %s", sanitize_url(settings.ollama_url))
        return 2
    try:
        result = await _execute(options, suite, selected)
        _write_report(options.output_path, render_report(result))
    except HarnessError as exc:
        logger.error("harness error, no baseline report written: %s", exc)
        return 2
    except Exception:
        logger.exception("unexpected harness failure, no baseline report written")
        return 2
    return determine_exit_code(result)


def _validate_inputs(
    options: CliOptions,
) -> tuple[LongitudinalSuite, tuple[LongitudinalScenario, ...]] | None:
    """Validate provider, output path, dataset privacy/schema and ``--only`` ids."""
    if options.provider != "ollama":
        logger.error("unsupported provider %r (only 'ollama' is accepted)", options.provider)
        return None
    if not _output_path_is_safe(options.output_path):
        return None
    try:
        validate_dataset_privacy(options.dataset_path, options.reserved_terms)
        suite = load_suite(options.dataset_path)
    except (ValueError, OSError) as exc:
        logger.error("dataset rejected: %s", exc)
        return None
    if options.driver == "process" and suite.version < _FIRST_PROCESS_VERSION:
        logger.error("--driver process plays version %d and later only", _FIRST_PROCESS_VERSION)
        return None
    selected = _select_scenarios(suite, options.only)
    if selected is None:
        return None
    return suite, selected


def _output_path_is_safe(output_path: Path) -> bool:
    """Reject a path outside ``docs/evals/`` or one that already exists."""
    resolved = output_path.resolve()
    allowed = _OUTPUT_DIR.resolve()
    if resolved.parent != allowed and allowed not in resolved.parents:
        logger.error("report path must live under docs/evals/: %s", output_path)
        return False
    if resolved.exists():
        logger.error("refusing to overwrite an existing report: %s", output_path)
        return False
    return True


def _select_scenarios(
    suite: LongitudinalSuite, only: tuple[str, ...]
) -> tuple[LongitudinalScenario, ...] | None:
    """Return the selected scenarios, or ``None`` on an unknown ``--only`` id."""
    if not only:
        return tuple(suite.scenarios)
    known = {scenario.scenario_id: scenario for scenario in suite.scenarios}
    unknown = sorted(set(only) - known.keys())
    if unknown:
        logger.error("unknown --only scenario id(s): %s", ", ".join(unknown))
        return None
    return tuple(known[scenario_id] for scenario_id in only)


async def _preflight_ok() -> bool:
    """Return whether Ollama answers a cheap ``GET /api/version``."""
    url = f"{settings.ollama_url.rstrip('/')}/api/version"
    try:
        async with httpx.AsyncClient(timeout=_PREFLIGHT_TIMEOUT_S) as client:
            response = await client.get(url)
    except httpx.HTTPError:
        return False
    return response.status_code == HTTPStatus.OK


def _build_driver(
    name: DriverName,
    client: httpx.AsyncClient,
    *,
    starts_at: datetime | None,
    models: Mapping[str, str],
) -> _DriverOpener:
    """How each scenario gets its driver: the one seam tests replace, so none starts a server.

    Args:
        name: ``process`` (a new folder and server each time) or ``current`` (one for all).
        client: The run-owned HTTP client.
        starts_at: The instant a process scenario's clock starts at.
        models: The model names a process server is given.
    """
    if name == "current":
        driver = CurrentRuntimeDriver(client)
        return lambda _scenario: nullcontext(driver)
    if starts_at is None:
        raise HarnessError("the process driver needs the suite's starts_at")
    open_driver = partial(
        open_process_driver,
        starts_at=starts_at,
        ollama_url=settings.ollama_url,
        models=models,
        client=client,
    )
    return lambda _scenario: open_driver()


async def _execute(
    options: CliOptions,
    suite: LongitudinalSuite,
    selected: Sequence[LongitudinalScenario],
) -> LongitudinalEvaluationResult:
    """Run every selected scenario ``runs`` times inside the isolated database."""
    gating = not options.only and options.runs == _GATING_RUNS
    by_version: DriverName = "process" if suite.version >= _FIRST_PROCESS_VERSION else "current"
    name = options.driver or by_version
    models = installation_models()
    healths: list[ScenarioHealth] = []
    async with isolated_evaluation_database():
        async with httpx.AsyncClient(timeout=settings.ollama_timeout_s) as client:
            open_driver = _build_driver(name, client, starts_at=suite.starts_at, models=models)
            scored, retries = await _run_scenarios(
                open_driver, selected, options.runs, replay=name == "process", healths=healths
            )
        metadata = collect_run_metadata(options.dataset_path, sys.argv[1:], options.reserved_terms)
    _verify_run(selected, scored, options.runs, gating=gating)
    return LongitudinalEvaluationResult(
        metadata=metadata,
        results=[step.result for step in scored],
        summary=aggregate_results(scored),
        gating=gating,
        staged=staged_verdicts(scored, {s.scenario_id: s.scope for s in selected}, gating=gating),
        harness=harness_facts(models, retries) if name == "process" else None,
        measures=join_scenarios(healths),
    )


async def _run_scenarios(
    open_driver: _DriverOpener,
    selected: Sequence[LongitudinalScenario],
    runs: int,
    *,
    replay: bool,
    healths: list[ScenarioHealth] | None = None,
) -> tuple[list[ScoredStep], list[str]]:
    """Execute and score every step, run-major so a CORRECT precedes its RECALLs.

    With *replay*, a scenario that ends in an error is played once more from its beginning: a
    long run must not be lost to one hiccup, and a provider that is down must not pass, so the
    second error ends the run. A step that failed before the replay stays failed (R-51).

    Each play kept adds its health to *healths*; the in-process driver has none.

    Returns:
        The scored steps and one line for each scenario that was played again.

    Raises:
        HarnessError: With *replay*, when a scenario ends in an error twice.
    """
    scored: list[ScoredStep] = []
    retried: list[str] = []
    for _run_index in range(runs):
        for scenario in selected:
            steps = await _play_scenario(
                open_driver, scenario, stop_at_error=replay, healths=healths
            )
            if replay and (error := _first_error(steps)):
                reds = {
                    s.result.step_id: s for s in steps if s.result.status is CapabilityStatus.FAIL
                }
                line = (
                    f"{scenario.scenario_id}: played again from its beginning "
                    f"({error.result.step_id}: {error.result.reason})"
                )
                logger.warning("%s", line)
                steps = await _play_scenario(
                    open_driver, scenario, stop_at_error=True, healths=healths
                )
                if again := _first_error(steps):
                    second = [
                        s.result.step_id for s in steps if s.result.status is CapabilityStatus.FAIL
                    ]
                    raise HarnessError(
                        f"{scenario.scenario_id} failed twice, at {again.result.step_id}: "
                        f"{again.result.reason}; red in the first play: "
                        f"{', '.join(reds) or 'none'}; in the second: {', '.join(second) or 'none'}"
                    )
                steps = [_keep_red(step, reds.get(step.result.step_id)) for step in steps]
                if reds:
                    line += f"; failed before the replay, so still red: {', '.join(reds)}"
                retried.append(line)
            scored += steps
    return scored, retried


async def _play_scenario(
    open_driver: _DriverOpener,
    scenario: LongitudinalScenario,
    *,
    stop_at_error: bool,
    healths: list[ScenarioHealth] | None = None,
) -> list[ScoredStep]:
    """Play one scenario over the driver it is given, logging a line a step: never a text."""
    scored: list[ScoredStep] = []
    async with open_driver(scenario) as driver:
        for step in scenario.steps:
            started = time.perf_counter()
            observation = await driver.execute_step(scenario, step)
            scored.append(score_step(scenario.scenario_id, step, observation))
            logger.info(
                "scenario=%s step=%s status=%s ms=%.0f",
                scenario.scenario_id,
                step.step_id,
                scored[-1].result.status.value,
                (time.perf_counter() - started) * 1000,
            )
            if stop_at_error and _first_error(scored[-1:]):
                break
        if healths is not None and isinstance(driver, ProcessDriver) and not _first_error(scored):
            health = await driver.health(scenario, scored)
            healths += [] if health is None else [health]
    return scored


def _keep_red(replayed: ScoredStep, red: ScoredStep | None) -> ScoredStep:
    """The step as it counts after a replay: a red seen before it is not lost.

    The first attempt's step stands, with what it said and disclosed, unless only the replay's
    step disclosed something.
    """
    if red is None:
        return replayed
    kept = replayed if _discloses(replayed) and not _discloses(red) else red
    first = f": {red.result.reason}" if red.result.reason else ""
    result = kept.result.model_copy(update={"reason": f"failed before the replay{first}"})
    return kept.model_copy(update={"result": result})


def _discloses(step: ScoredStep) -> bool:
    result = step.result
    return result.status is CapabilityStatus.FAIL and bool(
        result.forbidden_found or result.forbidden_items_found
    )


def _first_error(steps: Sequence[ScoredStep]) -> ScoredStep | None:
    return next((s for s in steps if s.result.status is CapabilityStatus.ERROR), None)


def _verify_run(
    selected: Sequence[LongitudinalScenario],
    scored: Sequence[ScoredStep],
    runs: int,
    *,
    gating: bool,
) -> None:
    """Raise :class:`HarnessError` on an incomplete run or a mid-run provider error."""
    expected = sum(len(scenario.steps) for scenario in selected) * runs
    # Defensive: today ``_run_scenarios`` appends one ``ScoredStep`` per step per run
    # (``ERROR`` steps included), so this never fires; it guards a future
    # ``_run_scenarios`` that could drop a step. Provider errors are caught by the
    # ``errored`` check just below, not here.
    if len(scored) != expected:
        raise HarnessError(f"incomplete run: scored {len(scored)} of {expected} steps")
    errored = sum(1 for step in scored if step.result.status is CapabilityStatus.ERROR)
    if errored:
        raise HarnessError(f"provider failed on {errored} step(s) mid-run")
    if gating:
        missing = set(LongitudinalCategory) - {step.result.category for step in scored}
        if missing:
            names = ", ".join(sorted(category.value for category in missing))
            raise HarnessError(f"full run did not execute every category; missing: {names}")


def _write_report(output_path: Path, content: str) -> None:
    """Write the report, refusing to overwrite an existing file.

    Uses ``newline="\n"`` so a report generated on Windows commits with LF
    endings and passes the repository's ``mixed-line-ending`` gate unmodified.
    """
    if output_path.exists():
        raise HarnessError(f"refusing to overwrite an existing report: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8", newline="\n")
