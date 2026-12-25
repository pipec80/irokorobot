"""The benchmark's driver over the real server in a child process (Plan 0097 D-8, Task 10).

One :class:`ProcessDriver` plays one scenario over its own folder and database. Turns are posted
as the robot posts them, a restart stops the process and starts another, and ``forget`` and the
alta's fields are the real ``iroko-admin``. Only the senses are replaced
(``scripts/harness_protocol.py``). What cannot be done is ``UNSUPPORTED`` and never imitated.

A step's ``ERROR`` says the harness or the model failed, so nothing was judged. ``FAIL`` is set
here only for a restart or a command that did not end well; everything else observed is a
``PASS`` for the scorer to judge.

Audio contract of the turns posted: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import logging
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import TYPE_CHECKING, Final

import httpx
from server.settings import Settings, settings

from scripts.harness_process import HarnessPerson, HarnessServer, Senses
from scripts.harness_protocol import (
    COMPRESSED_CADENCES,
    MODEL_SETTINGS,
    REDIRECTED_SETTINGS,
    REPLACED_SENSES,
    SWITCHES_ON,
)
from scripts.longitudinal_eval_driver import CurrentRuntimeDriver
from scripts.longitudinal_eval_inspection import (
    forget_targets,
    inspect_derivatives,
    observed_items,
    provenance_of,
    read_export,
    row_exists,
)
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    HarnessFacts,
    LongitudinalOperation,
    ProbeObservation,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence
    from datetime import datetime

    from scripts.harness_process import TurnResult
    from scripts.longitudinal_eval_models import LongitudinalScenario, LongitudinalStep

logger = logging.getLogger(__name__)

#: Invented, like every person of the dataset.
_PIN: Final = "271828"
_FOLDER_PREFIX: Final = "iroko-bench-"
#: A real model writes a session's summary on the CPU: longer than the harness's default.
_SETTLE_TIMEOUT_S: Final = 300.0
#: Windows may hold a folder for a moment after the child that wrote in it ends.
_REMOVE_TRIES: Final = 20
_REMOVE_WAIT_S: Final = 0.5
#: The event the server logs for every call to the model that failed (``llm_transport``).
_MODEL_FAILED_EVENT: Final = '"event": "ollama.failed"'
#: Settings the child takes from the product's defaults that change what a turn does.
_COMPARED_DEFAULTS: Final = ("ollama_timeout_s", "household_timezone")

_SCOPE_REASONS: Final = {
    "family": "a family-profile scenario: this driver plays the personal profile only",
    "pending": "a pending scenario: the capability is not built yet",
}
#: Task 12 builds these two.
_NOT_BUILT: Final = {
    LongitudinalOperation.BACKUP: "backup is not built yet in this driver",
    LongitudinalOperation.RESTORE: "restore is not built yet in this driver",
}
#: After an unbuilt restore, whatever a step shows is not what it asks about.
_AFTER_NO_RESTORE: Final = "not built yet: the restore before this step did not happen"


def _observation(
    status: CapabilityStatus,
    *,
    response: str = "",
    reason: str | None = None,
    latency_ms: float = 0.0,
    items: tuple[str, ...] = (),
    provenance: Mapping[str, str] | None = None,
    derivatives: Mapping[str, bool] | None = None,
) -> ProbeObservation:
    return ProbeObservation.model_validate(
        {
            "status": status,
            "response": response,
            "observed_items": items,
            "observed_provenance": dict(provenance or {}),
            "latency_ms": latency_ms,
            "reason": reason,
            "inspected_derivatives": dict(derivatives or {}),
        }
    )


def _error(reason: str) -> ProbeObservation:
    return _observation(CapabilityStatus.ERROR, reason=f"{reason}; no content")


def _judged(
    failure: str | None, response: str, derivatives: Mapping[str, bool] | None = None
) -> ProbeObservation:
    """``FAIL`` with its closed reason, or ``PASS`` for the scorer to judge."""
    status = CapabilityStatus.PASS if failure is None else CapabilityStatus.FAIL
    return _observation(status, response=response, reason=failure, derivatives=derivatives)


def _senses(scenario: LongitudinalScenario, step: LongitudinalStep) -> Senses:
    """The actor alone in view; a stranger's face and voice are vectors nobody enrolled."""
    actor = scenario.actors[step.actor_id].actor_id
    return Senses(text=step.message, faces=(actor,), voice=actor if step.voice else None)


def _model_failures(folder: Path) -> int:
    """How many calls to the model the server's logs say have failed."""
    return sum(
        path.read_text(encoding="utf-8", errors="replace").count(_MODEL_FAILED_EVENT)
        for path in (folder / "logs").glob("*.log")
    )


def _turn_failure(result: TurnResult) -> str | None:
    """Why this turn's words say nothing about the memory, if so."""
    if not result.completed:
        return f"the server did not answer the turn (HTTP {result.status_code})"
    if Settings.model_fields["llm_fallback_phrase"].default in result.spoken:
        return "the model failed: the robot said its fallback phrase"
    return None


def _command_failure(command: str, code: int | None) -> str | None:
    """Why an ``iroko-admin`` command that should have succeeded did not, if so."""
    if code == 0:
        return None
    if code is None:
        return f"iroko-admin {command} did not ask what a person would answer"
    return f"iroko-admin {command} ended with exit {code}"


class ProcessDriver:
    """Play one scenario against one server; a new one for every scenario and run."""

    def __init__(self, server: HarnessServer, client: httpx.AsyncClient) -> None:
        """Take a server that has not started.

        Args:
            server: The harness over this scenario's folder, its clock already set.
            client: The run's HTTP client, for the extraction steps.
        """
        self._server = server
        self._current = CurrentRuntimeDriver(client)
        self._not_built: str | None = None

    @staticmethod
    def people(scenario: LongitudinalScenario) -> list[HarnessPerson]:
        """The owner the scenario is about; an unknown person is set up nowhere."""
        return [
            HarnessPerson(actor.actor_id, actor.actor_id.title(), "owner")
            for actor in scenario.actors.values()
            if actor.role == "subject"
        ]

    async def execute_step(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        """Execute one step; the server starts at the first step that needs it.

        Args:
            scenario: The scenario this driver plays.
            step: Its next step.

        Returns:
            What was observed. ``ERROR`` carries a closed reason and no content.
        """
        if step.operation is LongitudinalOperation.EXTRACT:
            return await self._current.execute_step(scenario, step)
        if refusal := self._refusal(scenario, step):
            return _observation(CapabilityStatus.UNSUPPORTED, reason=refusal)
        started = time.perf_counter()
        observation = await self._attempt(scenario, step)
        if observation.latency_ms:
            return observation
        elapsed = (time.perf_counter() - started) * 1000
        return observation.model_copy(update={"latency_ms": elapsed})

    async def _attempt(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        """Do the step; a failure of the harness or of the model is an ``ERROR``."""
        try:
            await self._ensure_started(scenario)
            failures = _model_failures(self._server.folder)
            observation = await self._perform(scenario, step)
            if _model_failures(self._server.folder) > failures:
                return _error("the model failed during the step")
        except TimeoutError:
            return _error("the server did not finish in time")
        except (httpx.HTTPError, RuntimeError, OSError, sqlite3.Error) as exc:
            logger.debug("The harness failed", exc_info=True)
            return _error(f"the harness failed ({type(exc).__name__})")
        return observation

    def _refusal(self, scenario: LongitudinalScenario, step: LongitudinalStep) -> str | None:
        if reason := _SCOPE_REASONS.get(scenario.scope) or self._not_built:
            return reason
        if step.operation is LongitudinalOperation.RESTORE:
            self._not_built = _AFTER_NO_RESTORE
        return _NOT_BUILT.get(step.operation)

    async def _ensure_started(self, scenario: LongitudinalScenario) -> None:
        if not self._server.running:
            await self._server.prepare(self.people(scenario), pin=_PIN)
            await self._server.start()

    async def _perform(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        if step.admin_field is not None:
            return await self._admin_field(step, step.admin_field)
        match step.operation:
            case LongitudinalOperation.RESTART:
                return await self._restart(step)
            case LongitudinalOperation.FORGET:
                return await self._forget(step.message)
            case LongitudinalOperation.INSPECT_DERIVATIVES:
                return await self._inspect(step.message)
            case _:
                return await self._turn(scenario, step)

    async def _turn(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        result = await self._server.turn(_senses(scenario, step))
        await self._server.settle(_SETTLE_TIMEOUT_S)
        if failure := _turn_failure(result):
            return _error(failure)
        items: tuple[str, ...] = ()
        provenance: dict[str, str] = {}
        expected = step.expected
        if expected.expected_provenance or expected.expected_items or expected.forbidden_items:
            export = read_export(await self._server.export_copy(pin=_PIN))
            items = observed_items(export)
            if expected.expected_provenance:
                provenance = provenance_of(export, step.message, scenario.actors)
        return _observation(
            CapabilityStatus.PASS,
            response=" ".join(result.spoken),
            latency_ms=result.latency_ms,
            items=items,
            provenance=provenance,
        )

    async def _restart(self, step: LongitudinalStep) -> ProbeObservation:
        before = self._server.pid
        try:
            code: int | None = await self._server.stop()
        except RuntimeError:  # it had to be killed
            code = None
        self._server.advance(timedelta(days=step.advance_days))
        await self._server.start()
        await self._server.settle(_SETTLE_TIMEOUT_S)
        failure = None
        if code is None:
            failure = "the server did not stop by itself"
        elif code != 0:
            failure = f"the server ended with exit code {code}"
        elif self._server.pid == before:
            failure = "the restart kept the same process"
        return _judged(failure, "restart: the server stopped and another process started")

    @contextlib.asynccontextmanager
    async def _stopped(self) -> AsyncIterator[None]:
        """The server stopped for ``iroko-admin``, and started again afterwards."""
        await self._server.stop()
        try:
            yield
        finally:
            await self._server.start()
            await self._server.settle(_SETTLE_TIMEOUT_S)

    async def _command(self, *argv: str, answers: Sequence[str]) -> tuple[int | None, list[str]]:
        """Run ``iroko-admin``; ``None`` when it did not ask what a person would answer."""
        try:
            return await self._server.admin(*argv, answers=answers)
        except RuntimeError:
            logger.debug("iroko-admin and its script disagree", exc_info=True)
            return None, []

    async def _admin_field(self, step: LongitudinalStep, field: str) -> ProbeObservation:
        async with self._stopped():
            code, lines = await self._command("add", field, answers=[step.message, "SI", _PIN])
        return _judged(_command_failure("add", code), " ".join(lines))

    async def _forget(self, canary: str) -> ProbeObservation:
        """What a person would do: export, find the rows that hold it, forget each."""
        codes: list[int | None] = []
        folder = self._server.folder
        async with self._stopped():
            export = read_export(await self._server.export_copy(pin=_PIN))
            for kind, row_id in forget_targets(export, canary):
                if row_exists(folder, kind, row_id):  # an earlier one may have taken it
                    code, _ = await self._command("forget", kind, str(row_id), answers=[_PIN, "SI"])
                    codes.append(code)
            derivatives = await asyncio.to_thread(inspect_derivatives, folder, canary)
        failure = next((f for code in codes if (f := _command_failure("forget", code))), None)
        said = f"iroko-admin forget: {len(codes)} command(s), exit codes {codes}"
        return _judged(failure, said, derivatives)

    async def _inspect(self, canary: str) -> ProbeObservation:
        async with self._stopped():
            found = await asyncio.to_thread(inspect_derivatives, self._server.folder, canary)
        said = " ".join(f"{name}={'present' if left else 'absent'}" for name, left in found.items())
        return _judged(None, said, found)


async def _remove(folder: Path) -> None:
    """Delete a scenario's folder, waiting while Windows still holds it."""
    for _ in range(_REMOVE_TRIES):
        try:
            shutil.rmtree(folder)
        except OSError:
            await asyncio.sleep(_REMOVE_WAIT_S)
        else:
            return
    logger.warning("A temporary folder could not be deleted: %s", folder)


@contextlib.asynccontextmanager
async def open_process_driver(
    *,
    starts_at: datetime,
    ollama_url: str,
    models: Mapping[str, str],
    client: httpx.AsyncClient,
) -> AsyncIterator[ProcessDriver]:
    """A driver over a new folder and database, both gone afterwards, its server dead.

    Args:
        starts_at: The instant the server's clock starts at.
        ollama_url: Where the child finds the models.
        models: The model names it is given, keyed by ``MODEL_SETTINGS``.
        client: The run's HTTP client.

    Yields:
        The driver for one scenario.
    """
    folder = Path(tempfile.mkdtemp(prefix=_FOLDER_PREFIX))
    try:
        server = HarnessServer(folder, ollama_url=ollama_url, now=starts_at, models=models)
        try:
            yield ProcessDriver(server, client)
        finally:
            await server.kill()
    finally:
        await _remove(folder)


def installation_models() -> dict[str, str]:
    """This installation's model names, so the robot measured is the one to be delivered."""
    return {name: str(getattr(settings, name.lower())) for name in MODEL_SETTINGS}


def harness_facts(models: Mapping[str, str], retries: Sequence[str]) -> HarnessFacts:
    """What a report of a process run must name.

    Args:
        models: The model names the child was given.
        retries: The scenarios played again, each with why.

    Returns:
        What was replaced, changed and left out.
    """
    notes = [
        "The child reads no .env: every setting not listed here, thresholds included, is the "
        "product's default. The model names are this installation's.",
        *(
            f"This installation's {name.upper()} differs from the default the child used."
            for name in _COMPARED_DEFAULTS
            if getattr(settings, name) != Settings.model_fields[name].default
        ),
        "Time: the child's clock starts at the suite's starts_at and ticks on, and a restart may "
        "move it whole days. time.monotonic is not moved, nor is SQLite's 'now': what SQLite "
        "stamps itself carries the real date (Plan 0097 D-9).",
        "Provenance and observed items are read from the owner's own export (iroko-admin export "
        "all, over a copy of the database). The export of a confirmed fact names no asserter.",
        "Observed items are the current facts, relations and proposals. The product proposes "
        "only likes, dislikes and prefers, so another forbidden item is met by the words.",
        "Derivatives: the rows of fact, episode, summary and embedding, orphan vectors, and for "
        "cache the bytes of omnibot.db, its WAL and deletions.jsonl, read as UTF-8 with accents "
        "and case folded, plus the terms of the text indexes. The export, the logs, spoken.jsonl "
        "and senses.json are copies of the harness or the owner: not searched.",
        "Backup and restore are not built in this driver: they are UNSUPPORTED, and so is every "
        "step after a restore.",
    ]
    return HarnessFacts(
        replaced_senses=list(REPLACED_SENSES),
        redirected_settings=list(REDIRECTED_SETTINGS),
        switches_on=list(SWITCHES_ON),
        cadences=[
            f"{c.setting}={c.used} (the product's is {c.product})" for c in COMPRESSED_CADENCES
        ],
        models=[f"{name}={value}" for name, value in models.items()],
        notes=notes,
        retries=list(retries),
    )
