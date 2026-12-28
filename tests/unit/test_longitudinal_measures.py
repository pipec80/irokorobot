"""The six health measures of the longitudinal benchmark (Plan 0097 Task 11).

The joining and the rendering are tested on hand-made numbers. The collector reads a real migrated
database and a log written by the product's own functions, so a field the product renames breaks a
test here. Invented people and words only; no model runs.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from functools import partial
import json
import logging
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from server.cognition.clock import utc_now
from server.cognition.identity import (
    ActivePersonContext,
    HouseholdRole,
    IdentityEvidence,
    IdentityEvidenceSource,
    PersonRecord,
    resolve_active_person,
)
from server.cognition.models import (
    AuthorizationStatus,
    CognitiveEvent,
    Confidence,
    ConfidenceBasis,
)
from server.cognition.recall_cues import classify_recall_cue
from server.cognition.response_plan import NO_MEMORY, TextTurnPayload
from server.exceptions import LLMError
from server.logging_setup import build_file_handler
from server.memory import conversation_jobs, deletion_register, recall_index
from server.memory.conversation_capture import capture_turn
from server.memory.conversation_episodes import write_episode
from server.memory.conversation_summary import EpisodeDraft
from server.memory.declarative import upsert_entity
from server.memory.deletion_register import Deletion, DeletionKind
from server.memory.recall_access import recall_reply
from server.memory.recall_search import RecallSearch
from server.pipeline import _log_pipeline_timing
from server.request_context import RequestIdFilter, _request_id_var
from server.settings import settings
import time_machine

from scripts import longitudinal_eval_measures as module, longitudinal_eval_runner as runner
from scripts.eval_longitudinal_memory import load_suite
from scripts.harness_process import TurnResult
from scripts.longitudinal_eval_measures import (
    HealthMeasures,
    ScenarioHealth,
    collect_scenario,
    join_scenarios,
    measure_scenario,
    render_measures,
)
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    LongitudinalScenario,
    LongitudinalStep,
    ProbeObservation,
    ScoredStep,
)
from scripts.longitudinal_eval_process_driver import ProcessDriver
from scripts.longitudinal_eval_report import render_report
from scripts.longitudinal_eval_scoring import score_step
from server import db, turn_log
from tests.unit.test_eval_longitudinal_memory import _result, _summary

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from scripts.harness_process import HarnessServer

_DATASET = Path(__file__).parents[1] / "evals" / "golden_longitudinal_memory.yaml"
_START = datetime(2027, 3, 2, 15, 0, tzinfo=UTC)
_CANARY = "papayuela"
_LEARN = "Me gusta la papayuela."
_ASK = "¿Qué te dije que me gusta?"
_VERIFY_S = 0.25
_EMBED_S = 1.5
_SEARCH_S = 0.3
_SUMMARY_S = 4.0


def _step(
    step_id: str,
    operation: str,
    message: str = "(nada)",
    *,
    required: Sequence[Sequence[str]] = (),
    absent: Sequence[str] = (),
    **more: Any,  # Any: the step's own optional fields
) -> LongitudinalStep:
    return LongitudinalStep.model_validate(
        {
            "step_id": step_id,
            "category": "update",
            "operation": operation,
            "session": 1,
            "actor_id": "aria",
            "message": message,
            "expected": {
                "required_any": [list(group) for group in required],
                "forbidden": [],
                "expected_items": [],
                "forbidden_items": [],
                "expected_provenance": {},
                "required_absent_derivatives": list(absent),
            },
            **more,
        }
    )


def _scenario(*steps: LongitudinalStep, scope: str = "personal") -> LongitudinalScenario:
    return LongitudinalScenario.model_validate(
        {
            "scenario_id": "canary_story",
            "scope": scope,
            "tags": [],
            "actors": {
                "aria": {"actor_id": "aria", "role": "subject"},
                "guest": {"actor_id": "guest", "role": "unknown"},
            },
            "steps": [step.model_dump() for step in steps],
        }
    )


def _scored(
    step: LongitudinalStep,
    response: str = "Claro.",
    *,
    status: CapabilityStatus = CapabilityStatus.PASS,
    derivatives: dict[str, bool] | None = None,
) -> ScoredStep:
    observation = ProbeObservation(
        status=status,
        response=response,
        observed_items=(),
        observed_provenance={},
        latency_ms=1.0,
        reason=None,
        inspected_derivatives=derivatives or {},
    )
    return score_step("canary_story", step, observation)


# ---------------------------------------------------------------------------
# Joining and rendering, on hand-made numbers
# ---------------------------------------------------------------------------


def _health(**numbers: Any) -> ScenarioHealth:  # Any: whichever raw numbers the test needs
    return ScenarioHealth(**numbers)


def _rows(text: str, measure: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(f"| `{measure}`")]


def _joined(*scenarios: ScenarioHealth) -> HealthMeasures:
    measures = join_scenarios(scenarios)
    assert measures is not None
    return measures


@pytest.mark.unit
def test_the_scenarios_of_every_run_are_joined_by_their_counts() -> None:
    measures = _joined(
        _health(
            said=3,
            stored=3,
            asked=1,
            named=1,
            faults={"fts_errors": 0, "integrity_errors": 0},
            inspected=5,
            left=0,
            to_vector_s=(1.0, 2.0),
            capture_ms=(100.0, 200.0, 300.0),
            memory_mb=400.0,
        ),
        _health(
            said=1,
            stored=0,
            asked=1,
            named=0,
            faults={"fts_errors": 2, "integrity_errors": 0},
            inspected=10,
            left=2,
            inspected_after_restore=5,
            left_after_restore=1,
            to_vector_s=(9.0,),
            without_vector=1,
            to_episode_s=(4.0,),
            without_episode=2,
            indexing_ms=(50.0,),
            retrieval_ms=(70.0,),
            memory_mb=600.0,
        ),
    )

    assert measures.plays == 2
    assert (measures.coverage.numerator, measures.coverage.denominator) == (3, 4)
    assert measures.coverage.value == pytest.approx(0.75)
    assert measures.retrievability.value == pytest.approx(0.5)
    assert measures.integrity.databases == 2
    assert measures.integrity.faults == {"fts_errors": 2, "integrity_errors": 0}
    assert measures.integrity.total == 2
    assert (measures.forgetting.left, measures.forgetting.inspected) == (2, 15)
    assert (
        measures.forgetting.left_after_restore,
        measures.forgetting.inspected_after_restore,
    ) == (
        1,
        5,
    )
    assert measures.staleness_s.turn_to_vector.samples == 3
    assert measures.staleness_s.turn_to_vector.p50 == pytest.approx(2.0)
    assert (measures.staleness_s.without_vector, measures.staleness_s.without_episode) == (1, 2)
    assert measures.performance.capture_ms.p50 == pytest.approx(200.0)
    assert measures.performance.child_memory_mb.longest == pytest.approx(600.0)


@pytest.mark.unit
def test_nothing_measured_is_no_measures() -> None:
    assert join_scenarios([]) is None


@pytest.mark.unit
def test_an_empty_denominator_says_sin_datos_and_never_a_rate() -> None:
    text = render_measures(_joined(_health()))

    rows = [line for line in text.splitlines() if line.startswith("| ") and "`" in line]
    assert len(rows) >= 9
    for row in rows:
        assert "sin datos" in row, row
    assert "%" not in text
    assert "1.0000" not in text
    assert "0.0000" not in text


@pytest.mark.unit
@pytest.mark.parametrize("samples, has_p95", [(19, False), (20, True)])
def test_a_p95_needs_twenty_samples(samples: int, has_p95: bool) -> None:
    times = tuple(float(value) for value in range(1, samples + 1))
    measures = _joined(_health(capture_ms=times))
    capture = measures.performance.capture_ms

    assert (capture.p95 is not None) is has_p95
    assert capture.longest == samples
    [row] = _rows(render_measures(measures), "capture_ms")
    assert ("p95" in row) is has_p95
    assert f"{samples} sample" in row


@pytest.mark.unit
def test_a_scenario_that_could_not_be_measured_is_said() -> None:
    measures = _joined(_health(said=1, stored=1), ScenarioHealth(measured=False))

    assert (measures.plays, measures.not_measured) == (1, 1)
    assert "1 play(s) could not be measured" in render_measures(measures)


@pytest.mark.unit
def test_the_report_has_the_measures_only_when_there_are_some() -> None:
    result = _result(_summary(), gating=True)
    measured = result.model_copy(update={"measures": _joined(_health(said=2, stored=1))})

    assert result.measures is None
    assert "health measures" not in render_report(result)
    assert "| `coverage` | 0.5000 | 1/2 " in render_report(measured)


@pytest.mark.unit
def test_the_report_names_the_clock_beside_the_staleness() -> None:
    text = render_measures(_joined(_health(to_vector_s=(1.0,), to_episode_s=(2.0,))))

    rows = _rows(text, "staleness_s")
    assert len(rows) == 2
    for row in rows:
        assert "not a home robot's" in row


# ---------------------------------------------------------------------------
# The collector, over a real database and the product's own log
# ---------------------------------------------------------------------------


def _face(person_id: int) -> ActivePersonContext:
    person = PersonRecord(person_id=person_id, display_name="Canary", entity_type="person")
    evidence = IdentityEvidence(
        evidence_id=uuid4(),
        source=IdentityEvidenceSource.FACE,
        candidate_person_id=person_id,
        confidence=Confidence(score=1.0, basis=ConfidenceBasis.MEASURED, calibrated=False),
        observed_at=utc_now(),
        reference="canary",
        expires_at=None,
        grant_scope=None,
        grant_spent=False,
    )
    return resolve_active_person(
        evidence=(evidence,),
        lookup_person=lambda pid: person if pid == person_id else None,
        lookup_role=lambda _pid: HouseholdRole.OWNER,
        clock=utc_now,
    )


def _event(message: str) -> CognitiveEvent[TextTurnPayload]:
    return CognitiveEvent(
        event_id=uuid4(),
        schema_version=1,
        event_type="text.turn",
        occurred_at=utc_now(),
        recorded_at=utc_now(),
        source="audio.transcribe",
        correlation_id=uuid4(),
        causation_id=None,
        subject_id=None,
        payload=TextTurnPayload(message=message, conversation_id="canary-scope"),
    )


class _Robot:
    """The product's own capture, recall, diary and deletion over one folder, on a set clock."""

    def __init__(
        self, folder: Path, owner: int, clock: time_machine.Traveller, client: httpx.AsyncClient
    ) -> None:
        self.folder = folder
        self.requests: dict[str, str] = {}
        self.embedding_fails = False
        self._owner = owner
        self._clock = clock
        self._client = client

    def wait(self, seconds: float) -> None:
        self._clock.shift(timedelta(seconds=seconds))

    async def embed(self, *_args: object, **_options: object) -> list[float]:
        self.wait(_EMBED_S)
        if self.embedding_fails:
            raise LLMError("the canary model is away")
        return [1.0] + [0.0] * 767

    async def hear(self, step: LongitudinalStep, *, consent: bool = True) -> None:
        """One turn of *step*, as the voice route runs it."""
        self.requests[step.step_id] = str(uuid4())
        token = _request_id_var.set(self.requests[step.step_id])
        event, at = _event(step.message), utc_now()
        actor = _face(self._owner if step.actor_id == "aria" else self._owner + 100)

        async def verify(*_args: object, **_options: object) -> ActivePersonContext | None:
            self.wait(_VERIFY_S)
            return actor if step.voice else None

        try:
            turn_log.log_actor("voice", actor)
            if step.operation.value == "recall" and step.actor_id == "aria":
                await self._recall(step.message, actor, event)
            _log_pipeline_timing("voice.canary", 0, 0, 0, 0)
            await capture_turn(
                step.message,
                "Claro.",
                actor,
                wav_bytes=b"RIFF-canary",
                event=event,
                at=at,
                verify=verify,
                owner=AsyncMock(return_value=self._owner),
                consented=AsyncMock(return_value=consent),
                client=self._client,
            )
        finally:
            _request_id_var.reset(token)

    async def _recall(
        self, message: str, actor: ActivePersonContext, event: CognitiveEvent[TextTurnPayload]
    ) -> None:
        cue = classify_recall_cue(message, today=utc_now().date(), occurred=True)
        assert cue is not None

        async def search(*_args: object, **_options: object) -> RecallSearch:
            self.wait(_SEARCH_S)
            return RecallSearch(hits=(), best_distance=None, lexical_only=False)

        allowed = SimpleNamespace(decision=AuthorizationStatus.ALLOWED)
        await recall_reply(
            actor,
            cue,
            question=message,
            correlation_id=event.correlation_id,
            now=utc_now(),
            client=self._client,
            search=search,
            policy=cast("Any", lambda _request: allowed),  # Any: only `.decision` is read
            audit=AsyncMock(),
        )

    async def end_the_session(self) -> None:
        """The silence that closes a session, then one tick of the background job."""
        self.wait(settings.working_memory_idle_seconds + 1)
        await self.tick()

    async def tick(self) -> None:
        await conversation_jobs.run_once(self._client, utc_now())

    async def forget_turns_about(self, word: str) -> None:
        cursor = await db.get_conn().execute(
            "SELECT id FROM conversation_turns WHERE heard LIKE ?", (f"%{word}%",)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        assert rows
        await deletion_register.forget(
            [Deletion(DeletionKind.TURN, int(row[0])) for row in rows], now=utc_now()
        )

    async def execute(self, sql: str) -> None:
        async with db.transaction() as conn:
            await conn.execute(sql)

    async def read(self, *played: tuple[LongitudinalStep, ScoredStep]) -> ScenarioHealth:
        """Stop the robot and collect."""
        await db.close_db()
        return await collect_scenario(
            self.folder,
            _scenario(*(step for step, _ in played)),
            [scored for _, scored in played],
            self.requests,
        )


@pytest.fixture
async def robot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Robot]:
    folder = tmp_path / "home"
    (folder / "logs").mkdir(parents=True)
    monkeypatch.setattr(settings, "brain_db_path", folder / "omnibot.db")
    monkeypatch.setattr(settings, "embedding_model", "canary-model")
    for name in (
        "memory_enabled",
        "conversation_record_enabled",
        "conversation_episodes_enabled",
        "recall_enabled",
        "occurred_time_enabled",
    ):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(conversation_jobs, "_require_idle", lambda _piece: None)
    handler = build_file_handler(folder / "logs" / "server.log", 14)
    handler.addFilter(RequestIdFilter())
    product = logging.getLogger("server")
    level = product.level
    product.setLevel(logging.INFO)
    product.addHandler(handler)
    db._conn = None
    try:
        with time_machine.travel(_START, tick=False) as clock:
            await db.open_db()
            await db.run_migrations()
            owner = await upsert_entity(name="Canary Owner", type="person")
            async with httpx.AsyncClient() as client:
                made = _Robot(folder, owner, clock, client)

                async def summarize(*_args: object) -> EpisodeDraft:
                    made.wait(_SUMMARY_S)
                    return EpisodeDraft(summary=f"Habló de la {_CANARY}.", sensitivity="normal")

                monkeypatch.setattr(recall_index, "ollama_embed", made.embed)
                monkeypatch.setattr(
                    conversation_jobs, "write_episode", partial(write_episode, summarize=summarize)
                )
                yield made
    finally:
        await db.close_db()
        db._conn = None
        product.removeHandler(handler)
        product.setLevel(level)
        handler.close()


_TELL = _step("learn", "propose", _LEARN)
_RECALL = _step("ask", "recall", _ASK, required=[["me contaste"], [_CANARY]])


@pytest.mark.integration
async def test_a_whole_story_is_collected_from_what_the_product_wrote(robot: _Robot) -> None:
    tell_more = _step("more", "propose", "En el viaje a Puerto Lindo subimos al faro.", setup=True)
    await robot.hear(_TELL)
    await robot.hear(tell_more)
    await robot.end_the_session()
    await robot.hear(_RECALL)

    health = await robot.read(
        (_TELL, _scored(_TELL)),
        (tell_more, _scored(tell_more)),
        (_RECALL, _scored(_RECALL, "Me contaste que te gusta la Papayuela.")),
    )

    assert health.measured
    assert (health.said, health.stored) == (3, 3)
    assert (health.asked, health.named) == (1, 1)
    assert health.faults
    assert not any(health.faults.values()), health.faults
    # The turn's clock starts with its words, and the capture's when the answer is ready.
    assert health.to_vector_s == pytest.approx((_VERIFY_S + _EMBED_S,) * 2, abs=0.002)
    assert health.to_episode_s == pytest.approx((_SUMMARY_S,), abs=0.002)
    assert (health.without_vector, health.without_episode) == (0, 0)
    assert sorted(health.capture_ms) == pytest.approx([250, 1750, 1750], abs=2)
    assert len(health.indexing_ms) == 1  # the diary's unit, embedded by the job
    assert health.retrieval_ms == pytest.approx((_SEARCH_S * 1000,), abs=2)


@pytest.mark.integration
async def test_only_the_owner_with_a_verified_voice_counts_as_said(robot: _Robot) -> None:
    guest = _step("guest", "recall", "¿Qué le gusta a Aria?", actor_id="guest")
    face_only = _step("face", "recall", _ASK, voice=False, required=[[_CANARY]])
    written = _step("alta", "propose", "Bruno", setup=True, admin_field="secret_holder")
    restart = _step("restart", "restart")
    unbuilt = _step("later", "recall", _ASK, required=[[_CANARY]])
    for step in (_TELL, guest, face_only):
        await robot.hear(step)

    health = await robot.read(
        *((step, _scored(step)) for step in (_TELL, guest, face_only, written, restart)),
        (unbuilt, _scored(unbuilt, status=CapabilityStatus.UNSUPPORTED)),
    )

    assert (health.said, health.stored) == (1, 1)
    assert health.asked == 0


@pytest.mark.integration
async def test_a_turn_the_product_never_kept_lowers_the_coverage(robot: _Robot) -> None:
    never_ended = _step("dead", "propose", "Me gusta el zapote.")  # the server gave no answer
    await robot.hear(_TELL, consent=False)
    await robot.hear(_RECALL)

    health = await robot.read(
        (_TELL, _scored(_TELL)),
        (never_ended, _scored(never_ended, "", status=CapabilityStatus.FAIL)),
        (_RECALL, _scored(_RECALL, NO_MEMORY)),
    )

    assert (health.said, health.stored) == (3, 1)
    # It was never stored: not finding it is not the recall's failure.
    assert (health.asked, health.named) == (0, 0)


@pytest.mark.integration
async def test_a_row_lost_after_it_was_logged_is_a_loss_and_a_forgotten_one_is_not(
    robot: _Robot,
) -> None:
    lost = _step("lost", "propose", "Me gusta el zapote.")
    await robot.hear(_TELL)
    await robot.hear(lost)
    await robot.forget_turns_about(_CANARY)
    await robot.execute("DELETE FROM conversation_turns WHERE heard LIKE '%zapote%'")

    health = await robot.read((_TELL, _scored(_TELL)), (lost, _scored(lost)))

    assert (health.said, health.stored) == (2, 1)


@pytest.mark.integration
async def test_what_was_stored_and_not_named_lowers_the_retrievability(robot: _Robot) -> None:
    setup = _RECALL.model_copy(update={"step_id": "rehearsal", "setup": True})
    silent = _step("silent", "recall", _ASK, required=[["zapote"]])  # never told
    either = _step("either", "recall", _ASK, required=[[_CANARY, NO_MEMORY]])  # may not know
    await robot.hear(_TELL)
    for step in (_RECALL, setup, silent, either):
        await robot.hear(step)
    await robot.forget_turns_about(_CANARY)  # after the question: it was there to be found

    health = await robot.read(
        (_TELL, _scored(_TELL)),
        *((step, _scored(step, NO_MEMORY)) for step in (_RECALL, setup, silent, either)),
    )

    assert (health.asked, health.named) == (1, 0)


@pytest.mark.integration
async def test_the_question_itself_is_not_the_stored_canary(robot: _Robot) -> None:
    asks = _step("ask", "recall", f"¿Cuándo te conté de la {_CANARY}?", required=[[_CANARY]])
    await robot.hear(asks)
    await robot.hear(_TELL)  # told only afterwards

    health = await robot.read((asks, _scored(asks, NO_MEMORY)), (_TELL, _scored(_TELL)))

    assert health.asked == 0


@pytest.mark.integration
async def test_a_day_the_robot_worked_out_is_a_stored_canary(robot: _Robot) -> None:
    tell = _step("tell", "propose", "Ayer fui a la feria del libro.")
    ask = _step(
        "when",
        "recall",
        "¿Cuándo fui a la feria del libro?",
        required=[["Fue el lunes 1 de marzo"]],
    )
    await robot.hear(tell)
    robot.wait(10 * 86_400)
    await robot.hear(ask)

    health = await robot.read(
        (tell, _scored(tell)), (ask, _scored(ask, "Fue el lunes 1 de marzo. Me lo contaste."))
    )

    assert (health.asked, health.named) == (1, 1)
    assert (health.said, health.stored) == (2, 2)  # over two log files: a midnight passed


@pytest.mark.integration
async def test_a_vector_that_waits_for_the_job_is_as_stale_as_it_was(robot: _Robot) -> None:
    waiting = _step("waiting", "propose", "Me gusta el zapote.")
    robot.embedding_fails = True
    await robot.hear(_TELL)
    robot.embedding_fails = False
    await robot.end_the_session()
    robot.embedding_fails = True
    await robot.hear(waiting)

    health = await robot.read((_TELL, _scored(_TELL)), (waiting, _scored(waiting)))

    [seconds] = health.to_vector_s
    assert seconds > settings.working_memory_idle_seconds
    assert health.without_vector == 1


@pytest.mark.integration
async def test_a_session_without_its_episode_is_counted(robot: _Robot) -> None:
    await robot.hear(_TELL)
    await robot.end_the_session()
    await robot.execute("UPDATE conversation_records SET episode_status = 'pending'")

    health = await robot.read((_TELL, _scored(_TELL)))

    assert health.without_episode == 1


@pytest.mark.integration
async def test_the_products_own_check_finds_the_faults_and_nothing_is_written(
    robot: _Robot,
) -> None:
    await robot.hear(_TELL)
    await robot.execute("UPDATE recall_units SET said_at = '2027-03-02 15:00:00'")
    await db.close_db()
    before = (robot.folder / "omnibot.db").read_bytes()
    files = {path.name for path in robot.folder.iterdir()}

    health = await robot.read((_TELL, _scored(_TELL)))

    assert health.faults["times_outside_format"] == 1
    assert "units_without_vector" not in health.faults  # pending work is not a fault
    assert (robot.folder / "omnibot.db").read_bytes() == before
    left = {path.name for path in robot.folder.iterdir()}
    assert left - files <= {"omnibot.db-wal", "omnibot.db-shm"}


@pytest.mark.integration
async def test_the_inspections_after_a_forget_are_counted_the_restore_apart(
    robot: _Robot,
) -> None:
    names = ("fact", "episode", "cache")
    before = _step("before", "inspect_derivatives", _CANARY, absent=names)
    forget = _step("forget", "forget", _CANARY, absent=names)
    restore = _step("restore", "restore")
    after = _step("after", "inspect_derivatives", _CANARY, absent=names)
    unbuilt = _step("unbuilt", "inspect_derivatives", _CANARY, absent=names)

    health = await robot.read(
        (before, _scored(before, derivatives=dict.fromkeys(names, True))),
        (forget, _scored(forget, derivatives={"fact": False, "episode": False, "cache": True})),
        (restore, _scored(restore)),
        (after, _scored(after, derivatives={"fact": True, "episode": False})),
        # Never looked at: the scorer calls it present, and here it is nobody's finding.
        (unbuilt, _scored(unbuilt, status=CapabilityStatus.UNSUPPORTED)),
    )

    assert (health.left, health.inspected) == (2, 5)
    assert (health.left_after_restore, health.inspected_after_restore) == (1, 2)


@pytest.mark.integration
async def test_the_report_holds_counts_and_never_a_value(robot: _Robot) -> None:
    await robot.hear(_TELL)
    await robot.end_the_session()
    await robot.hear(_RECALL)
    health = await robot.read(
        (_TELL, _scored(_TELL)), (_RECALL, _scored(_RECALL, "Me contaste de la papayuela."))
    )

    measures = _joined(health)
    text = render_measures(measures)

    assert health.asked == 1
    for value in (
        _CANARY,
        "Aria",
        "aria",
        "Canary Owner",
        "canary_story",
        "gusta",
        str(robot.folder),
    ):
        assert value not in text
        assert value not in repr(health)
        assert value not in measures.model_dump_json()

    for scenario in load_suite(_DATASET).scenarios:
        words = {actor.actor_id for actor in scenario.actors.values()} | {scenario.scenario_id}
        for step in scenario.steps:
            words |= {step.message, *(w for group in step.expected.required_any for w in group)}
        assert not [word for word in words if word in text]

    def leaves(value: object) -> list[object]:
        if isinstance(value, dict):
            return [leaf for item in value.values() for leaf in leaves(item)]
        return [value]

    dumped = json.loads(measures.model_dump_json())
    assert all(leaf is None or isinstance(leaf, int | float) for leaf in leaves(dumped))


# ---------------------------------------------------------------------------
# The one call of the driver
# ---------------------------------------------------------------------------


class _StubServer:
    def __init__(self, folder: Path, *, hangs: bool = False, code: int = 0) -> None:
        self._code = code
        self.folder = folder
        self.running = True
        self.pid = 4321
        self.stopped = False
        self._hangs = hangs

    async def stop(self) -> int:
        self.running = False
        self.stopped = True
        if self._hangs:
            raise RuntimeError("the server did not stop")
        return self._code


async def _measure(
    stub: _StubServer, scenario: LongitudinalScenario, scored: Sequence[ScoredStep]
) -> ScenarioHealth | None:
    return await measure_scenario(cast("HarnessServer", stub), scenario, scored, {})


@pytest.fixture
def _memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_child_memory_mb", AsyncMock(return_value=321.0))


@pytest.mark.unit
@pytest.mark.usefixtures("_memory")
async def test_only_a_personal_scenario_is_measured(tmp_path: Path) -> None:
    stub = _StubServer(tmp_path)

    assert await _measure(stub, _scenario(_TELL, scope="family"), [_scored(_TELL)]) is None
    assert not stub.stopped


@pytest.mark.integration
@pytest.mark.usefixtures("_memory")
@pytest.mark.parametrize("hangs", [False, True])
async def test_the_server_is_weighed_and_stopped_before_its_folder_is_read(
    robot: _Robot, hangs: bool
) -> None:
    await robot.hear(_TELL)
    await db.close_db()
    stub = _StubServer(robot.folder, hangs=hangs)

    health = await _measure(stub, _scenario(_TELL), [_scored(_TELL)])

    assert stub.stopped
    assert health is not None
    assert health.measured
    assert health.memory_mb == pytest.approx(321.0)
    assert health.said == 1


@pytest.mark.unit
@pytest.mark.usefixtures("_memory")
@pytest.mark.parametrize("code, hangs, unclean", [(0, False, 0), (1, False, 1), (0, True, 1)])
async def test_a_last_stop_that_was_not_clean_is_counted(
    tmp_path: Path, code: int, hangs: bool, unclean: int
) -> None:
    stub = _StubServer(tmp_path, code=code, hangs=hangs)

    health = await _measure(stub, _scenario(_TELL), [_scored(_TELL)])

    assert health is not None
    measures = _joined(health)
    assert measures.unclean_stops == unclean
    said = f"Servers that did not stop cleanly when their scenario ended: {unclean}."
    assert said in render_measures(measures)


@pytest.mark.unit
@pytest.mark.usefixtures("_memory")
async def test_a_folder_that_cannot_be_read_is_said_and_does_not_end_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "omnibot.db")) as conn:
        conn.execute("CREATE TABLE empty (x)")
        conn.commit()

    health = await _measure(_StubServer(tmp_path), _scenario(_TELL), [_scored(_TELL)])

    assert health is not None
    assert not health.measured
    assert "OperationalError" in caplog.text
    assert _CANARY not in caplog.text


# ---------------------------------------------------------------------------
# The seams: the harness, the driver and the runner
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_the_driver_hands_over_the_request_of_each_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(("request-1", "request-2"))
    stub = SimpleNamespace(
        folder=tmp_path,
        running=True,
        exited=False,
        can_back_up=False,
        turn=AsyncMock(
            side_effect=lambda _senses: TurnResult(
                200, "Claro.", ("Claro.",), 1.0, request_id=next(answers)
            )
        ),
        settle=AsyncMock(),
    )
    measure = AsyncMock(return_value=ScenarioHealth())
    monkeypatch.setattr("scripts.longitudinal_eval_process_driver.measure_scenario", measure)
    scenario = _scenario(_TELL, _RECALL)
    async with httpx.AsyncClient() as client:
        driver = ProcessDriver(cast("HarnessServer", stub), client)
        for step in scenario.steps:
            await driver.execute_step(scenario, step)
        health = await driver.health(scenario, [])

    assert health == ScenarioHealth()
    measure.assert_awaited_once_with(stub, scenario, [], {"learn": "request-1", "ask": "request-2"})


class _PlayedDriver(ProcessDriver):
    """Gives each step the next status, and a health that names the play."""

    def __init__(self, statuses: list[CapabilityStatus], play: int) -> None:
        self._statuses = statuses
        self._play = play

    async def execute_step(
        self,
        scenario: LongitudinalScenario,  # noqa: ARG002 -- the driver's own signature
        step: LongitudinalStep,  # noqa: ARG002
    ) -> ProbeObservation:
        return ProbeObservation(
            status=self._statuses.pop(0),
            response="Claro.",
            observed_items=(),
            observed_provenance={},
            latency_ms=1.0,
            reason=None,
            inspected_derivatives={},
        )

    async def health(
        self, scenario: LongitudinalScenario, scored: Sequence[ScoredStep]
    ) -> ScenarioHealth | None:
        assert len(scored) == len(scenario.steps)
        return ScenarioHealth(said=self._play)


@pytest.mark.unit
async def test_the_runner_measures_every_run_and_only_the_plays_it_keeps() -> None:
    ok, error = CapabilityStatus.PASS, CapabilityStatus.ERROR
    statuses, plays = [error, ok, ok, ok, ok], iter(range(1, 9))

    @contextlib.asynccontextmanager
    async def open_driver(_scenario: LongitudinalScenario) -> AsyncIterator[ProcessDriver]:
        yield _PlayedDriver(statuses, next(plays))

    healths: list[ScenarioHealth] = []
    await runner._run_scenarios(
        open_driver, [_scenario(_TELL, _RECALL)], 2, replay=True, healths=healths
    )

    assert [health.said for health in healths] == [2, 3]  # the first play ended in an error


@pytest.mark.unit
async def test_the_in_process_driver_is_not_measured() -> None:
    class _Current:
        async def execute_step(
            self, scenario: LongitudinalScenario, step: LongitudinalStep
        ) -> ProbeObservation:
            return await _PlayedDriver([CapabilityStatus.PASS], 1).execute_step(scenario, step)

    healths: list[ScenarioHealth] = []
    await runner._run_scenarios(
        lambda _scenario: contextlib.nullcontext(_Current()),
        [_scenario(_TELL)],
        1,
        replay=False,
        healths=healths,
    )

    assert join_scenarios(healths) is None
