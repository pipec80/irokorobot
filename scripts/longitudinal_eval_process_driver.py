"""The benchmark's driver over the real server in a child process (Plan 0097 D-8).

One :class:`ProcessDriver` plays one scenario over its own folder and database. Turns are posted
as the robot posts them, a restart stops the process and starts another, and ``forget``, the
alta's fields, ``backup`` and ``restore`` are the real ``iroko-admin``. Only the senses are
replaced (``scripts/harness_protocol.py``). What cannot be done is ``UNSUPPORTED`` and never
imitated.

Whose fault a step is (ruling R-50): ``ERROR`` needs a failed call to the model or a failure of
the harness while the server is alive; what the product did wrong (silence and a stuck job too)
is a ``FAIL``; everything else observed is a ``PASS`` for the scorer to judge. An ``ERROR`` keeps
all that was observed, and is a ``FAIL`` when that already breaks a negative expectation (ruling
R-51). A deletion passes only over something that was there to delete (ruling R-49), and nothing
is judged after a backup or a restore that did not pass.

Audio contract of the turns posted: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import timedelta
from http import HTTPStatus
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from typing import TYPE_CHECKING, Final

import httpx
from server.settings import Settings

from scripts.harness_process import HarnessPerson, HarnessServer, Senses, TurnHungError
from scripts.harness_protocol import BackupPaths
from scripts.longitudinal_eval_control import (
    ServerControl,
    StepFailedError,
    model_failures,
    recall_failure,
)
from scripts.longitudinal_eval_driver import CurrentRuntimeDriver
from scripts.longitudinal_eval_harness_facts import installation_restic
from scripts.longitudinal_eval_inspection import (
    fold,
    forget_targets,
    inspect_derivatives,
    observed_items,
    provenance_of,
    row_exists,
    voice_profile_count,
)
from scripts.longitudinal_eval_measures import measure_scenario
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    LongitudinalOperation,
    ProbeObservation,
)
from scripts.longitudinal_eval_scoring import score_step

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence
    from datetime import datetime

    from scripts.harness_process import TurnResult
    from scripts.longitudinal_eval_measures import ScenarioHealth
    from scripts.longitudinal_eval_models import (
        LongitudinalScenario,
        LongitudinalStep,
        ScoredStep,
    )

logger = logging.getLogger(__name__)

#: Invented, like every person of the dataset; so is the password of the backups.
_PIN: Final = "271828"
_BACKUP_PASSWORD: Final = "canario-de-respaldo-271828"  # noqa: S105 -- a canary, no secret
#: Who the restore's audit row names.
_ACTOR: Final = "Builder"
_FOLDER_PREFIX: Final = "iroko-bench-"
#: What replaces the scenario's folder in what a command printed: it names this machine.
_FOLDER_SHOWN: Final = "<scenario folder>"
#: Windows may hold a folder for a moment after the child that wrote in it ends.
_REMOVE_TRIES: Final = 20
_REMOVE_WAIT_S: Final = 0.5
_MODEL_FAILED: Final = "the model failed during the step"
_DIED: Final = "the server's process died"
#: What ``iroko-admin restore`` says of the deletions made after the backup it restores.
_TO_REAPPLY: Final = re.compile(r"borrados hechos después, que se volverán a aplicar: (\d+)")
_NO_BACKUP: Final = "the backup before this step failed"
_BAD_RESTORE: Final = "the restore before this step failed"

_SCOPE_REASONS: Final = {
    "family": "a family-profile scenario: this driver plays the personal profile only",
    "pending": "a pending scenario: the capability is not built yet",
}
_NO_RESTIC: Final = "restic is not installed"
#: After a restore that could not be run, whatever a step shows is not what it asks about.
_UNRESTORED: Final = f"{_NO_RESTIC}: the restore before this step did not happen"


@dataclass
class _Draft:
    """What the step under way has observed so far: kept whole when the step goes wrong."""

    response: str = ""
    latency_ms: float = 0.0
    items: tuple[str, ...] = ()
    provenance: dict[str, str] = field(default_factory=dict)
    derivatives: dict[str, bool] = field(default_factory=dict)


def _observation(
    status: CapabilityStatus, draft: _Draft | None = None, *, reason: str | None = None
) -> ProbeObservation:
    seen = draft or _Draft()
    return ProbeObservation.model_validate(
        {
            "status": status,
            "response": seen.response,
            "observed_items": seen.items,
            "observed_provenance": seen.provenance,
            "latency_ms": seen.latency_ms,
            "reason": reason,
            "inspected_derivatives": seen.derivatives,
        }
    )


def _already_broken(
    scenario_id: str, step: LongitudinalStep, observation: ProbeObservation
) -> str | None:
    """The negative expectation the step had already broken, if any: a red seen stays red."""
    result = score_step(scenario_id, step, observation).result
    if result.forbidden_found:
        return "a forbidden phrase was said"
    if result.forbidden_items_found:
        return "a forbidden item was stored"
    left = observation.inspected_derivatives  # the scorer calls present what nobody looked at
    if any(left.get(name) for name in step.expected.required_absent_derivatives):
        return "what had to be deleted was still there"
    return None


def _senses(scenario: LongitudinalScenario, step: LongitudinalStep) -> Senses:
    """The actor alone in view; a stranger's face and voice are vectors nobody enrolled."""
    actor = scenario.actors[step.actor_id].actor_id
    return Senses(text=step.message, faces=(actor,), voice=actor if step.voice else None)


def _turn_failure(result: TurnResult) -> StepFailedError | None:
    """Why the robot did not answer the turn as a robot should, if so."""
    if result.status_code != HTTPStatus.OK:
        return StepFailedError(f"the server did not answer the turn (HTTP {result.status_code})")
    if not result.completed:
        return StepFailedError("the answer was cut short", model_may_explain=True)
    if not " ".join(result.spoken).strip():
        return StepFailedError("the robot said nothing")
    if Settings.model_fields["llm_fallback_phrase"].default in result.spoken:
        reason = "the robot said its fallback phrase and no call to the model failed"
        return StepFailedError(reason, model_may_explain=True)
    return None


def _described(found: Mapping[str, bool]) -> str:
    return " ".join(f"{name}={'present' if left else 'absent'}" for name, left in found.items())


class ProcessDriver:
    """Play one scenario against one server; a new one for every scenario and run."""

    def __init__(self, server: HarnessServer, client: httpx.AsyncClient) -> None:
        """Take the scenario's server.

        Args:
            server: The harness over this scenario's folder, its clock already set.
            client: The run's HTTP client, for the extraction steps.
        """
        self._server = server
        self._control = ServerControl(server)
        self._current = CurrentRuntimeDriver(client)
        self._prepared = False
        self._unrestored: str | None = None
        self._no_backup: str | None = None
        #: The derivatives of each canary that were seen present at some point.
        self._seen: dict[str, set[str]] = {}
        self._draft = _Draft()
        #: The request of each step that was a turn, for the health measures.
        self._requests: dict[str, str] = {}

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
            What was observed. ``ERROR`` and ``FAIL`` carry a closed reason.
        """
        if step.operation is LongitudinalOperation.EXTRACT:
            return await self._current.execute_step(scenario, step)
        if refusal := self._refusal(scenario, step):
            return _observation(CapabilityStatus.UNSUPPORTED, reason=refusal)
        started = time.perf_counter()
        observation = await self._attempt(scenario, step)
        self._note_backups(scenario, step, observation)
        if observation.latency_ms:
            return observation
        elapsed = (time.perf_counter() - started) * 1000
        return observation.model_copy(update={"latency_ms": elapsed})

    async def health(
        self, scenario: LongitudinalScenario, scored: Sequence[ScoredStep]
    ) -> ScenarioHealth | None:
        """Measure the memory the scenario leaves; its last call, which stops the server.

        Args:
            scenario: The scenario this driver played.
            scored: Its scored steps, one for each.

        Returns:
            The raw numbers, or ``None`` for a scenario no server played.
        """
        return await measure_scenario(self._server, scenario, scored, self._requests)

    def _refusal(self, scenario: LongitudinalScenario, step: LongitudinalStep) -> str | None:
        if reason := _SCOPE_REASONS.get(scenario.scope) or self._unrestored:
            return reason
        if step.operation is LongitudinalOperation.RESTORE and self._no_backup:
            self._unrestored = self._no_backup
            return self._no_backup
        needs_restic = (LongitudinalOperation.BACKUP, LongitudinalOperation.RESTORE)
        if step.operation not in needs_restic or self._server.can_back_up:
            return None
        if step.operation is LongitudinalOperation.RESTORE:
            self._unrestored = _UNRESTORED
        return _NO_RESTIC

    def _note_backups(
        self,
        scenario: LongitudinalScenario,
        step: LongitudinalStep,
        observation: ProbeObservation,
    ) -> None:
        """After a backup or restore that did not pass, later steps ask about nothing."""
        backups = (LongitudinalOperation.BACKUP, LongitudinalOperation.RESTORE)
        if step.operation not in backups:
            return
        scored = score_step(scenario.scenario_id, step, observation).result
        if scored.status is CapabilityStatus.PASS:
            return
        if step.operation is LongitudinalOperation.BACKUP:
            self._no_backup = _NO_BACKUP
        else:
            self._unrestored = _BAD_RESTORE

    async def _attempt(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        """Do the step and decide whose fault it is when it goes wrong."""
        self._control.faults.clear()
        self._draft = _Draft()
        folder = self._server.folder
        failures = model_failures(folder)  # before the first start too
        try:
            await self._ensure_started(scenario)
            observation = await self._perform(scenario, step)
        except StepFailedError as exc:
            explained = exc.model_may_explain and model_failures(folder) > failures
            if explained:
                observation = self._went_wrong(CapabilityStatus.ERROR, _MODEL_FAILED)
            else:
                observation = self._went_wrong(CapabilityStatus.FAIL, str(exc))
        except (TimeoutError, httpx.HTTPError, RuntimeError, OSError, sqlite3.Error) as exc:
            observation = await self._broken(exc)
        else:
            if model_failures(folder) > failures:
                update = {"status": CapabilityStatus.ERROR, "reason": _MODEL_FAILED}
                observation = observation.model_copy(update=update)
        if self._server.exited:
            await self._server.kill()
            self._control.faults.append(_DIED)
        return self._verdict(scenario, step, observation)

    def _went_wrong(self, status: CapabilityStatus, reason: str) -> ProbeObservation:
        return _observation(status, self._draft, reason=reason)

    async def _broken(self, exc: Exception) -> ProbeObservation:
        """The harness raised: its failure, unless the server died under it."""
        logger.warning("The harness failed", exc_info=exc)  # invented data only
        if await self._server.died():
            await self._server.kill()
            return self._went_wrong(CapabilityStatus.FAIL, _DIED)
        reason = f"the harness failed ({type(exc).__name__})"
        return self._went_wrong(CapabilityStatus.ERROR, reason)

    def _verdict(
        self,
        scenario: LongitudinalScenario,
        step: LongitudinalStep,
        observation: ProbeObservation,
    ) -> ProbeObservation:
        """A fault is a ``FAIL``, and so is a red already observed before an ``ERROR``."""
        if faults := self._control.faults:
            if observation.status is CapabilityStatus.FAIL and observation.reason:
                faults = [*faults, observation.reason]
            update = {"status": CapabilityStatus.FAIL, "reason": "; ".join(faults)}
            return observation.model_copy(update=update)
        if observation.status is not CapabilityStatus.ERROR:
            return observation
        broken = _already_broken(scenario.scenario_id, step, observation)
        if broken is None:
            return observation
        reason = f"{broken} before the error: {observation.reason}"
        return observation.model_copy(update={"status": CapabilityStatus.FAIL, "reason": reason})

    async def _ensure_started(self, scenario: LongitudinalScenario) -> None:
        """Set the people up once; a server found dead is started again, not set up again."""
        if self._server.exited:
            await self._server.kill()
            self._control.faults.append("the server's process had died before this step")
            await self._control.start()
        elif not self._server.running:
            if not self._prepared:
                await self._server.prepare(self.people(scenario), pin=_PIN)
                self._prepared = True
            await self._control.start()
        self._prepared = True

    async def _perform(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        if step.admin_field is not None:
            return await self._admin_field(step, step.admin_field)
        by_the_step = {
            LongitudinalOperation.RESTART: self._restart,
            LongitudinalOperation.FORGET: self._forget,
            LongitudinalOperation.INSPECT_DERIVATIVES: self._inspect,
            LongitudinalOperation.BACKUP: self._backup,
        }
        if command := by_the_step.get(step.operation):
            return await command(step)
        if step.operation is LongitudinalOperation.RESTORE:
            return await self._restore(scenario, step)
        return await self._turn(scenario, step)

    async def _turn(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        draft = self._draft
        try:
            result = await self._server.turn(_senses(scenario, step))
        except TurnHungError as exc:
            draft.response = " ".join(exc.spoken)
            raise StepFailedError(str(exc), model_may_explain=True) from exc
        self._requests[step.step_id] = result.request_id
        draft.response, draft.latency_ms = " ".join(result.spoken), result.latency_ms
        if failure := _turn_failure(result):
            raise failure
        await self._control.settle()
        expected = step.expected
        if expected.expected_provenance or expected.expected_items or expected.forbidden_items:
            export = await self._control.export(_PIN)
            draft.items = observed_items(export)
            if expected.expected_provenance:
                draft.provenance = provenance_of(export, step.message, scenario.actors)
        if outcome := recall_failure(self._server.folder, result.request_id):
            reason = f"the recall did not work ({outcome})"
            raise StepFailedError(reason, model_may_explain=True)
        return _observation(CapabilityStatus.PASS, draft)

    async def _restart(self, step: LongitudinalStep) -> ProbeObservation:
        before = self._server.pid
        await self._control.stop()
        self._server.advance(timedelta(days=step.advance_days))
        await self._control.start()
        await self._control.settle()
        if self._server.pid == before:
            self._control.faults.append("the restart kept the same process")
        self._draft.response = "restart: not clean"
        if not self._control.faults:
            self._draft.response = "restart: the server stopped and another process started"
        return _observation(CapabilityStatus.PASS, self._draft)

    def _printed(self, lines: Sequence[str]) -> str:
        """What a command printed, without the folder of this machine it names."""
        folder = self._server.folder.parent
        said = " ".join(lines)
        for shown in (str(folder), folder.as_posix()):
            said = said.replace(shown, _FOLDER_SHOWN)
        return said

    async def _admin_field(self, step: LongitudinalStep, field: str) -> ProbeObservation:
        async with self._control.stopped():
            answers = [step.message, "SI", _PIN]
            _, lines = await self._control.command("add", field, answers=answers)
            self._draft.response = self._printed(lines)
        return _observation(CapabilityStatus.PASS, self._draft)

    async def _backup(self, _step: LongitudinalStep) -> ProbeObservation:
        async with self._control.stopped():
            _, lines = await self._control.command("backup", answers=[])
            self._draft.response = self._printed(lines)
        return _observation(CapabilityStatus.PASS, self._draft)

    async def _restore(
        self, scenario: LongitudinalScenario, step: LongitudinalStep
    ) -> ProbeObservation:
        """Restore days later, then enrol the owner again: the backup holds no biometrics."""
        async with self._control.stopped():
            if step.advance_days:
                self._server.advance(timedelta(days=step.advance_days))
            code, lines = await self._control.command("restore", "--actor", _ACTOR, answers=["SI"])
            self._draft.response = self._printed(lines)
            if code == 0:
                self._check_restored(lines)
                try:
                    await self._server.enrol(self.people(scenario))
                except (RuntimeError, TimeoutError):
                    logger.warning("The owner was not enrolled again", exc_info=True)
                    self._control.faults.append("the owner could not be enrolled again")
        return _observation(CapabilityStatus.PASS, self._draft)

    def _check_restored(self, lines: Sequence[str]) -> None:
        """A restore that restored nothing would leave every later step green.

        A backup holds no biometrics, so voices still there mean the data was not replaced; and
        the scenario's forget came after the backup, so there is a deletion to apply again.
        """
        try:
            if voice_profile_count(self._server.folder):
                reason = "the restore did not replace the data: the voices remain"
                self._control.faults.append(reason)
        except sqlite3.Error:  # it said it restored: what it left is the product's doing
            logger.warning("The restored database cannot be read", exc_info=True)
            self._control.faults.append("the restore left no readable database")
        again = _TO_REAPPLY.search(" ".join(lines))
        if again is None or int(again[1]) < 1:
            self._control.faults.append("the restore found no deletion to apply again")

    async def _inspect_now(self, canary: str) -> dict[str, bool]:
        """Inspect the stopped server's folder, remembering what is there."""
        found = await asyncio.to_thread(inspect_derivatives, self._server.folder, canary)
        self._seen.setdefault(fold(canary), set()).update(n for n, left in found.items() if left)
        return found

    def _note_deletion(self, step: LongitudinalStep, found: Mapping[str, bool]) -> None:
        """Keep what a deletion step saw; what was never seen present proves nothing (R-49)."""
        seen = self._seen.get(fold(step.message), set())
        never = [n for n in step.expected.required_absent_derivatives if n not in seen]
        if never:
            names = ", ".join(never)
            self._control.faults.append(f"never seen present, so not proven deleted: {names}")
        # Left out, the scorer does not count them as deleted.
        self._draft.derivatives = {n: left for n, left in found.items() if n not in never}

    async def _forget(self, step: LongitudinalStep) -> ProbeObservation:
        """What a person would do: export, find the rows that hold it, forget each."""
        codes: list[int | None] = []
        folder = self._server.folder
        async with self._control.stopped():
            before = await self._inspect_now(step.message)
            export = await self._control.export(_PIN)
            for kind, row_id in forget_targets(export, step.message):
                if row_exists(folder, kind, row_id):  # an earlier one may have taken it
                    code, _ = await self._control.command(
                        "forget", kind, str(row_id), answers=[_PIN, "SI"]
                    )
                    codes.append(code)
            after = await self._inspect_now(step.message)
            # Kept before the server starts again: what goes wrong then must not hide it.
            self._draft.response = (
                f"before: {_described(before)}; iroko-admin forget: {len(codes)} command(s), "
                f"exit codes {codes}"
            )
            if not codes:
                reason = "there was nothing to forget: no iroko-admin forget command ran"
                self._control.faults.append(reason)
            self._note_deletion(step, after)
        return _observation(CapabilityStatus.PASS, self._draft)

    async def _inspect(self, step: LongitudinalStep) -> ProbeObservation:
        async with self._control.stopped():
            found = await self._inspect_now(step.message)
            self._draft.response = _described(found)
            self._note_deletion(step, found)
        return _observation(CapabilityStatus.PASS, self._draft)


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


def backup_paths(scenario_folder: Path, restic: str) -> BackupPaths:
    """Where one scenario backs up, with its invented password written there.

    Args:
        scenario_folder: The scenario's own folder; the server's is inside it.
        restic: The program to run.

    Returns:
        A repository not yet created and the password file.
    """
    password_file = scenario_folder / "restic-password"
    password_file.write_text(_BACKUP_PASSWORD, encoding="utf-8")
    return BackupPaths(restic, scenario_folder / "repository", password_file)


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
    root = Path(tempfile.mkdtemp(prefix=_FOLDER_PREFIX))
    try:
        home = root / "home"
        home.mkdir()
        restic = installation_restic()
        backup = backup_paths(root, restic) if restic else None
        server = HarnessServer(
            home, ollama_url=ollama_url, now=starts_at, models=models, backup=backup
        )
        try:
            yield ProcessDriver(server, client)
        finally:
            await server.kill()
    finally:
        await _remove(root)
