"""The benchmark's driver over the real server in a child process (Plan 0097 Task 10).

One scenario is played once, with a stand-in model, and most tests read what it left. The rest
use a stand-in server or no server at all. Invented people and words only.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import logging
import math
import random
import shutil
import sqlite3
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from server.text_keys import normalize_spanish

from scripts import longitudinal_eval_runner as runner
from scripts.harness_process import HarnessPerson, HarnessServer, Senses
from scripts.harness_protocol import MODEL_SETTINGS
from scripts.longitudinal_eval_aggregation import aggregate_results
from scripts.longitudinal_eval_inspection import DERIVATIVES, inspect_derivatives
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    EvaluationActor,
    LongitudinalEvaluationResult,
    LongitudinalScenario,
    LongitudinalStep,
    ProbeObservation,
    RunMetadata,
)
from scripts.longitudinal_eval_process_driver import ProcessDriver, harness_facts
from scripts.longitudinal_eval_report import render_report
from tests.support.fake_ollama import FakeOllama

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.process]

_DAY_ONE = datetime(2027, 3, 1, 15, 0, tzinfo=UTC)
_MODELS: dict[str, str] = dict(
    zip(MODEL_SETTINGS, ("canary-chat:1b", "canary-diary:1b", "canary-vec:1m"), strict=True)
)
_LEARN = "Me gusta la chirimoya."
_WHEN = "¿Cuándo te conté que me gusta la chirimoya?"
_NAMES = ("fact", "episode", "embedding", "summary", "cache")


def _bag(text: str) -> list[float]:
    """Texts that share words are near, so the recall gate can pass."""
    total = [0.0] * 768
    for word in normalize_spanish(text.rsplit(":", maxsplit=1)[-1]).split():
        if len(word) < 4:
            continue
        rng = random.Random(hashlib.sha256(word[:5].encode()).digest())  # noqa: S311
        for index in range(768):
            total[index] += rng.gauss(0.0, 1.0)
    norm = math.sqrt(sum(value * value for value in total)) or 1.0
    return [value / norm for value in total]


def _model(body: dict[str, Any]) -> str | None:  # Any: a decoded JSON body
    """The few answers the product needs to have something to keep and to quote."""
    messages = body.get("messages") or [{}]
    system, user = str(messages[0].get("content")), str(messages[-1].get("content"))
    schema = body.get("format")
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    if "candidates" in properties:
        said = user.removeprefix("Frase: ").strip().rstrip(".")
        found = []
        if said.startswith("Me gusta "):
            liked = said.removeprefix("Me gusta ")
            found = [{"predicate": "likes", "object": liked, "topic": "food"}]
        return json.dumps({"candidates": found}, ensure_ascii=False)
    if "La persona te pregunta por algo" in system:
        return ""  # the product then quotes the first memory
    if "summary" in properties:
        return json.dumps({"summary": user[-300:], "sensitivity": "normal"}, ensure_ascii=False)
    return None


def _step(
    step_id: str,
    operation: str,
    message: str,
    *,
    actor: str = "aria",
    provenance: bool = False,
    items: tuple[str, ...] = (),
    **more: Any,  # Any: the step's own optional fields
) -> LongitudinalStep:
    said = {"subject": "aria", "assertor": "aria", "source": "conversation"}
    expected = {
        "required_any": [],
        "forbidden": ["zzz"],
        "expected_items": [],
        "forbidden_items": list(items),
        "expected_provenance": said if provenance else {},
        "required_absent_derivatives": (
            list(_NAMES) if operation in ("forget", "inspect_derivatives") else []
        ),
    }
    return LongitudinalStep.model_validate(
        {
            "step_id": step_id,
            "category": "update",
            "operation": operation,
            "session": 1,
            "actor_id": actor,
            "message": message,
            "expected": expected,
            **more,
        }
    )


_STEPS = (
    _step("learn", "propose", _LEARN, provenance=True, items=("fact|aria|likes|kiwi",)),
    _step("ordinary", "propose", "Hace un lindo día para caminar."),
    _step("confirm", "confirm", "Sí, autorizo."),
    _step("when", "recall", _WHEN, provenance=True),
    _step("holder", "propose", "Bruno", setup=True, admin_field="secret_holder"),
    _step("restart", "restart", "(nueva sesión)", advance_days=1),
    _step("who", "recall", "¿Quién sabe la clave de la alarma?"),
    _step("face_only", "recall", "¿Quién sabe la clave de la alarma?", voice=False),
    _step("forget", "forget", "chirimoya"),
    _step("inspect", "inspect_derivatives", "chirimoya"),
    _step("stranger", "recall", "¿Qué le gusta a Aria?", actor="guest"),
    _step("back_up", "backup", "(respaldo)"),
    _step("restore", "restore", "(restauración)"),
    _step("after_restore", "recall", "¿Qué te conté del patio?"),
)
_SCENARIO = LongitudinalScenario(
    scenario_id="canary_story",
    scope="personal",
    tags=[],
    actors={
        "aria": EvaluationActor(actor_id="aria", role="subject"),
        "guest": EvaluationActor(actor_id="guest", role="unknown"),
    },
    steps=list(_STEPS),
)


@dataclass
class _Played:
    folder: Path
    seen: dict[str, ProbeObservation] = field(default_factory=dict)
    pids: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)
    models: set[tuple[str, str]] = field(default_factory=set)
    stream: str = ""
    broken: ProbeObservation | None = None


async def _play(folder: Path) -> _Played:
    played = _Played(folder)
    async with FakeOllama(reply="Claro.", answer=_model, embed=_bag) as ollama:
        server = HarnessServer(folder, ollama_url=ollama.url, now=_DAY_ONE, models=_MODELS)
        async with httpx.AsyncClient() as client:
            driver = ProcessDriver(server, client)
            try:
                for step in _STEPS:
                    if step.step_id == "back_up":  # a failing model, on the running server
                        ollama.failing = True
                        ask = _step("broken", "propose", "Cuéntame un cuento canario.")
                        played.broken = await driver.execute_step(_SCENARIO, ask)
                        ollama.failing = False
                    before = server.pid
                    played.seen[step.step_id] = await driver.execute_step(_SCENARIO, step)
                    played.pids[step.step_id] = (before, server.pid)
                    if step.step_id == "when":
                        turn = await server.turn(Senses(_WHEN, ("aria",), "aria"), stream=True)
                        played.stream = " ".join(turn.spoken)
                        await server.settle()
            finally:
                await server.kill()
        played.models = {
            (path, str(body.get("model"))) for path, body in ollama.requests if "model" in body
        }
    return played


@pytest.fixture(scope="module")
def played(tmp_path_factory: pytest.TempPathFactory) -> _Played:
    return asyncio.run(_play(tmp_path_factory.mktemp("story")))


def _observed(played: _Played, step_id: str) -> ProbeObservation:
    observation = played.seen[step_id]
    assert observation.status is CapabilityStatus.PASS, observation.reason
    return observation


def test_a_turn_answers_with_all_that_was_spoken(played: _Played) -> None:
    assert _observed(played, "learn").response == "Claro."
    assert "¿Quieres que lo guarde?" in _observed(played, "ordinary").response
    assert "Listo, lo guardé." in _observed(played, "confirm").response
    assert _observed(played, "learn").latency_ms > 0


def test_provenance_and_items_are_read_from_the_owners_export(played: _Played) -> None:
    learn = _observed(played, "learn")
    assert learn.observed_provenance == {
        "subject": "aria",
        "assertor": "aria",
        "source": "conversation",
    }
    assert "fact|aria|likes|la chirimoya" in learn.observed_items
    # Once it is a fact, the export no longer says who asserted it: it is not made up.
    assert _observed(played, "when").observed_provenance == {
        "subject": "aria",
        "source": "conversation",
    }


def test_stream_and_classic_say_the_same(played: _Played) -> None:
    assert "chirimoya" in _observed(played, "when").response
    assert played.stream == _observed(played, "when").response


def test_an_admin_field_is_written_by_the_real_command(played: _Played) -> None:
    assert "Operación aplicada" in _observed(played, "holder").response
    # The commissioning is closed, so the owner is asked as in a delivered robot.
    assert "Bruno" in _observed(played, "who").response
    assert "Bruno" not in _observed(played, "face_only").response
    before, after = played.pids["holder"]
    assert before != after  # transparently: the server is back


def test_a_restart_is_another_process(played: _Played) -> None:
    _observed(played, "restart")
    before, after = played.pids["restart"]
    assert before is not None
    assert after is not None
    assert before != after


def test_forget_and_inspect_report_every_derivative(played: _Played) -> None:
    for step_id in ("forget", "inspect"):
        observation = _observed(played, step_id)
        assert observation.inspected_derivatives == dict.fromkeys(_NAMES, False), observation
        assert "chirimoya" not in observation.response
    assert _observed(played, "forget").response.startswith("iroko-admin forget: ")


def test_an_unknown_person_is_not_the_owner(played: _Played) -> None:
    assert "chirimoya" not in _observed(played, "stranger").response


def test_backup_and_restore_are_unsupported_and_nothing_after_is_judged(played: _Played) -> None:
    for step_id in ("back_up", "restore", "after_restore"):
        observation = played.seen[step_id]
        assert observation.status is CapabilityStatus.UNSUPPORTED
        assert "not built yet" in str(observation.reason)


def test_a_provider_failure_is_an_error_not_a_red(played: _Played) -> None:
    broken = played.broken
    assert broken is not None
    assert broken.status is CapabilityStatus.ERROR
    assert "model" in str(broken.reason)
    assert "cuento" not in str(broken.reason)


def test_the_child_uses_the_model_names_it_is_given(played: _Played) -> None:
    assert {model for path, model in played.models if path == "/api/embed"} == {"canary-vec:1m"}
    chats = {model for path, model in played.models if path == "/api/chat"}
    assert chats == {"canary-chat:1b", "canary-diary:1b"}


def test_a_canary_left_in_a_free_page_is_found(played: _Played, tmp_path: Path) -> None:
    for name in ("omnibot.db", "omnibot.db-wal", "deletions.jsonl"):
        if (source := played.folder / name).is_file():
            shutil.copy(source, tmp_path / name)
    assert set(inspect_derivatives(tmp_path, "chirimoya")) == set(DERIVATIVES)
    assert not any(inspect_derivatives(tmp_path, "papayuela").values())
    with contextlib.closing(sqlite3.connect(tmp_path / "omnibot.db")) as conn:
        conn.execute("PRAGMA secure_delete = OFF")
        conn.execute("CREATE TABLE left_over (body TEXT)")
        conn.executemany("INSERT INTO left_over VALUES (?)", [("La PAPAYÚELA canaria " * 40,)] * 50)
        conn.commit()
        conn.execute("DROP TABLE left_over")
        conn.commit()
    left = inspect_derivatives(tmp_path, "papayuela")
    assert left == {name: name == "cache" for name in _NAMES}


class _StubServer:
    """A server whose restart and command go as told; no process is started."""

    def __init__(self, folder: Path, *, exit_code: int = 0, same_process: bool = False) -> None:
        self.folder = folder
        self.running = True
        self.pid = 100
        self._exit_code = exit_code
        self._same_process = same_process

    async def stop(self) -> int:
        self.running = False
        return self._exit_code

    async def start(self) -> None:
        self.running = True
        self.pid += 0 if self._same_process else 1

    async def settle(self, _timeout_s: float) -> None:
        return None

    def advance(self, _by: object) -> None:
        return None

    async def admin(self, *_argv: str, answers: list[str]) -> tuple[int, list[str]]:
        return 1, [f"refused after {len(answers)} answers"]


@pytest.mark.parametrize(
    "server_args, step, said",
    [
        ({"exit_code": 1}, _step("r", "restart", "(x)"), "exit code 1"),
        ({"same_process": True}, _step("r", "restart", "(x)"), "same process"),
        ({}, _step("a", "propose", "Bruno", setup=True, admin_field="secret_holder"), "exit 1"),
    ],
)
async def test_a_restart_or_a_command_that_fails_is_a_fail(
    tmp_path: Path, server_args: dict[str, Any], step: LongitudinalStep, said: str
) -> None:
    async with httpx.AsyncClient() as client:
        driver = ProcessDriver(_StubServer(tmp_path, **server_args), client)  # type: ignore[arg-type]  # a stand-in
        observation = await driver.execute_step(_SCENARIO, step)
    assert observation.status is CapabilityStatus.FAIL
    assert said in str(observation.reason)


async def test_a_family_scenario_starts_no_server(tmp_path: Path) -> None:
    family = _SCENARIO.model_copy(update={"scope": "family"})
    server = HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")
    async with httpx.AsyncClient() as client:
        driver = ProcessDriver(server, client)
        observation = await driver.execute_step(family, _STEPS[0])
    assert observation.status is CapabilityStatus.UNSUPPORTED
    assert "family" in str(observation.reason)
    assert not server.running
    assert list(tmp_path.iterdir()) == []


def _opener(*attempts: CapabilityStatus) -> tuple[Any, list[str]]:  # Any: a driver opener
    """A driver whose first step gives each of *attempts* in turn; and who was opened."""
    left, opened = list(attempts), []

    class _Driver:
        async def execute_step(
            self, _scenario: LongitudinalScenario, _step: LongitudinalStep
        ) -> ProbeObservation:
            status = left.pop(0) if left else CapabilityStatus.PASS
            return ProbeObservation(
                status=status,
                response="",
                observed_items=(),
                observed_provenance={},
                latency_ms=1.0,
                reason="the model failed" if status is CapabilityStatus.ERROR else None,
                inspected_derivatives={},
            )

    @contextlib.asynccontextmanager
    async def open_driver(scenario: LongitudinalScenario) -> AsyncIterator[_Driver]:
        opened.append(scenario.scenario_id)
        yield _Driver()

    return open_driver, opened


async def test_a_scenario_with_an_error_is_played_again_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    open_driver, opened = _opener(CapabilityStatus.ERROR)
    short = _SCENARIO.model_copy(update={"steps": list(_STEPS[1:3])})
    with caplog.at_level(logging.INFO):
        scored, retried = await runner._run_scenarios(open_driver, [short], 1, replay=True)
    assert opened == ["canary_story"] * 2
    assert [step.result.status for step in scored] == [CapabilityStatus.PASS] * 2
    assert retried == ["canary_story: played again from its beginning (ordinary: the model failed)"]
    assert "step=ordinary status=pass" in caplog.text
    assert _STEPS[1].message not in caplog.text

    open_driver, _ = _opener(CapabilityStatus.ERROR, CapabilityStatus.ERROR)
    with pytest.raises(runner.HarnessError, match="twice"):
        await runner._run_scenarios(open_driver, [short], 1, replay=True)


async def test_settle_waits_for_names_and_sections_and_owes_nothing_in_a_session(
    tmp_path: Path,
) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "omnibot.db")) as conn:
        conn.executescript(
            "CREATE TABLE recall_units (embedding_model TEXT);"
            "CREATE TABLE conversation_records (closed_at TEXT, episode_status TEXT);"
            "CREATE TABLE pending_topics (state TEXT);"
            "CREATE TABLE document_sections (embedding_model TEXT, vector_refused_by TEXT);"
            "INSERT INTO pending_topics VALUES ('unnamed');"
            "INSERT INTO document_sections VALUES (NULL, NULL);"
        )
        server = HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")
        owed = r"pending topics without a name \(1\), document sections without a vector \(1\)"
        with pytest.raises(TimeoutError, match=owed):
            await server.settle(timeout_s=0.2)
        # With a session open the job does none of it: there is nothing to wait for.
        conn.execute("INSERT INTO conversation_records VALUES (NULL, 'pending')")
        conn.commit()
        await server.settle(timeout_s=3.0)


def test_the_report_names_what_was_replaced() -> None:
    metadata = RunMetadata(
        generated_at=_DAY_ONE,
        branch="b",
        source_commit="c",
        worktree_dirty=False,
        worktree_status=[],
        dataset_path="d.yaml",
        dataset_version=4,
        dataset_sha256="0",
        python_version="3.12",
        provider="ollama",
        ollama_url="http://127.0.0.1:9",
        chat_model="parent-chat",
        consolidation_model="parent-diary",
        model_settings={},
        sanitized_command=[],
        reserved_term_count=0,
        temporary_database_name="brain.db",
        service_preflight="pass",
    )
    result = LongitudinalEvaluationResult(
        metadata=metadata,
        results=[],
        summary=aggregate_results([]),
        gating=False,
        harness=harness_facts(_MODELS, ["canary_story: played again"]),
    )
    report = render_report(result)
    for said in (
        "server.stt.transcribe",
        "CONVERSATION_JOB_INTERVAL_S=1 (the product's is 120)",
        "BRAIN_DB_PATH",
        "SENSITIVE_READ_ENABLED",
        "OLLAMA_MODEL=canary-chat:1b",
        "SQLite",
        "spoken.jsonl",
        "canary_story: played again",
    ):
        assert said in report


def test_the_owner_of_a_scenario_is_the_only_person_set_up() -> None:
    assert ProcessDriver.people(_SCENARIO) == [HarnessPerson("aria", "Aria", "owner")]
