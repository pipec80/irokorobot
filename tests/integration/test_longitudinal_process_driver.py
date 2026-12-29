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
import os
import random
import shutil
import signal
import sqlite3
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from server.logging_setup import JsonLinesFormatter
from server.settings import settings
from server.text_keys import normalize_spanish

from scripts import (
    harness_process,
    longitudinal_eval_process_driver as driver_mod,
    longitudinal_eval_runner as runner,
)
from scripts.eval_longitudinal_memory import load_suite
from scripts.harness_process import (
    HarnessPerson,
    HarnessServer,
    Senses,
    TurnHungError,
    TurnResult,
)
from scripts.harness_protocol import MODEL_SETTINGS, REPO_ROOT
from scripts.longitudinal_eval_aggregation import aggregate_results
from scripts.longitudinal_eval_harness_facts import differing_settings, harness_facts
from scripts.longitudinal_eval_inspection import (
    DERIVATIVES,
    inspect_derivatives,
    observed_items,
)
from scripts.longitudinal_eval_models import (
    CapabilityStatus,
    EvaluationActor,
    LongitudinalEvaluationResult,
    LongitudinalScenario,
    LongitudinalStep,
    ProbeObservation,
    RunMetadata,
)
from scripts.longitudinal_eval_process_driver import ProcessDriver, backup_paths
from scripts.longitudinal_eval_report import render_report
from scripts.longitudinal_eval_scoring import score_step
from tests.support.fake_ollama import FakeOllama
from tests.support.fake_restic import FakeRestic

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


async def _kill_the_child(server: HarnessServer) -> None:
    """End the server from outside, as a crash would."""
    assert server.pid is not None
    # Windows has no SIGKILL: there SIGTERM ends the process at once. Elsewhere SIGTERM asks for an
    # orderly stop, which waits for the turn that is still hanging.
    os.kill(server.pid, signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)
    for _ in range(200):
        if server.exited:
            return
        await asyncio.sleep(0.05)
    pytest.fail("the child did not end")


@dataclass
class _Played:
    folder: Path
    seen: dict[str, ProbeObservation] = field(default_factory=dict)
    pids: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)
    models: set[tuple[str, str]] = field(default_factory=set)
    stream: str = ""
    broken: ProbeObservation | None = None
    died: ProbeObservation | None = None
    after_death: ProbeObservation | None = None
    hung_after_answer: ProbeObservation | None = None
    hung_before_answer: ProbeObservation | None = None
    requests: dict[str, str] = field(default_factory=dict)


async def _hang(
    driver: ProcessDriver, server: HarnessServer, ollama: FakeOllama, *, answered: bool
) -> ProbeObservation:
    """A turn that the live server does not finish in the harness's time."""
    ask = _step("hung", "propose", "Cu\u00e9ntame otro cuento canario.")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(harness_process, "_TURN_TIMEOUT_S", 8.0)
        if answered:  # the answer comes; the line that says the request ended is never seen
            patch.setattr(server, "_log", SimpleNamespace(has_ended=lambda _id: False))
        else:
            patch.setattr(ollama, "_delay_s", 60.0)
        return await driver.execute_step(_SCENARIO, ask)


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
                        played.hung_after_answer = await _hang(
                            driver, server, ollama, answered=True
                        )
                        played.hung_before_answer = await _hang(
                            driver, server, ollama, answered=False
                        )
                        await _kill_the_child(server)
                        ask = _step("after_a_death", "recall", _WHEN)
                        played.died = await driver.execute_step(_SCENARIO, ask)
                        played.after_death = await driver.execute_step(_SCENARIO, ask)
                    before = server.pid
                    played.seen[step.step_id] = await driver.execute_step(_SCENARIO, step)
                    played.pids[step.step_id] = (before, server.pid)
                    if step.step_id == "when":
                        turn = await server.turn(Senses(_WHEN, ("aria",), "aria"), stream=True)
                        played.stream = " ".join(turn.spoken)
                        await server.settle()
            finally:
                played.requests = dict(driver._requests)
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
    said = _observed(played, "forget").response
    # There was something to delete in all five, and commands deleted it.
    before, _, ran = said.partition("; ")
    assert before.startswith("before: "), said
    seen = dict(entry.split("=") for entry in before.removeprefix("before: ").split())
    assert seen == dict.fromkeys(_NAMES, "present")
    assert ran == "iroko-admin forget: 4 command(s), exit codes [0, 0, 0, 0]"


def test_a_live_server_that_hangs_is_a_fail_and_what_it_said_is_kept(played: _Played) -> None:
    after, before = played.hung_after_answer, played.hung_before_answer
    assert after is not None
    assert before is not None
    for observation in (after, before):
        assert observation.status is CapabilityStatus.FAIL, observation.reason
        assert "did not finish" in str(observation.reason)
    assert "Claro." in after.response
    assert before.response == ""


def test_the_products_recall_line_names_the_turn_it_was_read_in(played: _Played) -> None:
    named = set()
    for path in (played.folder / "logs").glob("*.log"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if '"event": "recall.read"' in line:
                named.add(json.loads(line)["request_id"])
    assert played.requests["when"] in named


def test_a_child_that_died_is_a_fail_and_is_started_again(played: _Played) -> None:
    died, after = played.died, played.after_death
    assert died is not None
    assert died.status is CapabilityStatus.FAIL
    assert "died" in str(died.reason)
    assert after is not None
    assert after.status is CapabilityStatus.PASS, after.reason


def test_an_unknown_person_is_not_the_owner(played: _Played) -> None:
    assert "chirimoya" not in _observed(played, "stranger").response


def test_without_restic_backup_and_all_after_a_restore_are_unsupported(played: _Played) -> None:
    for step_id in ("back_up", "restore", "after_restore"):
        observation = played.seen[step_id]
        assert observation.status is CapabilityStatus.UNSUPPORTED
        assert "restic is not installed" in str(observation.reason)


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


def test_a_canary_stored_as_json_escapes_is_found(played: _Played, tmp_path: Path) -> None:
    for name in ("omnibot.db", "omnibot.db-wal"):
        if (source := played.folder / name).is_file():
            shutil.copy(source, tmp_path / name)
    stamp = "2027-03-01T15:00:00.000000+00:00"
    with contextlib.closing(sqlite3.connect(tmp_path / "omnibot.db")) as conn:
        conn.execute(
            "INSERT INTO entities (name,type,attributes,aliases,created_at,updated_at) "
            "VALUES ('Zeta','other','{}',?,?,?)",
            (json.dumps(["L\u00daCUMA"]), stamp, stamp),
        )
        conn.commit()
    found = inspect_derivatives(tmp_path, "l\u00facuma")
    assert found["fact"]
    assert found["cache"]


def test_an_archived_fact_or_relation_is_not_a_current_item() -> None:
    fact = {"subject_name": "Aria", "predicate": "likes", "lifecycle": "active"}
    relation = {"source_name": "Aria", "predicate": "knows", "target_name": "Bruno"}
    export = {
        "datos": [
            {**fact, "value_text": "kiwi", "archived_at": _DAY_ONE.isoformat()},
            {**fact, "value_text": "higo", "archived_at": None},
        ],
        "relaciones": [{**relation, "archived_at": _DAY_ONE.isoformat()}],
    }
    assert observed_items(export) == ("fact|aria|likes|higo",)


_SPOKEN = TurnResult(200, "Claro.", ("Claro.",), 1.0)
_FALLBACK = str(type(settings).model_fields["llm_fallback_phrase"].default)


def _recall_line(folder: Path, request_id: str, outcome: str) -> None:
    """The product's ``recall.read`` line, as its file handler writes it."""
    record = logging.LogRecord("server.memory.recall_access", 20, "", 0, "Recall", None, None)
    record.__dict__.update(event="recall.read", outcome=outcome, request_id=request_id)
    (folder / "logs").mkdir(exist_ok=True)
    with (folder / "logs" / "server.log").open("a", encoding="utf-8") as log:
        log.write(JsonLinesFormatter().format(record) + "\n")


class _StubServer:
    """A server that does as told; no process is started."""

    def __init__(
        self,
        folder: Path,
        *,
        exit_code: int = 0,
        same_process: bool = False,
        turn: TurnResult | Exception = _SPOKEN,
        settles: bool = True,
        model_fails_in: str = "",
        exited: bool = False,
        dies: bool = False,
        running: bool = True,
        can_back_up: bool = False,
        commands: dict[str, tuple[int, list[str]]] | None = None,
        hangs: str = "",
        recall: tuple[str, str] | None = None,
    ) -> None:
        self.folder = folder
        self.running = running
        self.exited = exited
        self.can_back_up = can_back_up
        self._commands = commands or {}
        self._hangs = hangs
        self._recall = recall
        self.pid = 100
        self.calls: list[str] = []
        self._exit_code = exit_code
        self._same_process = same_process
        self._turn = turn
        self._settles = settles
        self._model_fails_in = model_fails_in
        self._dies = dies

    def _called(self, name: str) -> None:
        self.calls.append(name)
        if name == self._model_fails_in:
            (self.folder / "logs").mkdir(exist_ok=True)
            with (self.folder / "logs" / "server.log").open("a", encoding="utf-8") as log:
                log.write('{"event": "ollama.failed"}\n')

    async def prepare(self, _people: object, **_pin: str) -> None:
        self._called("prepare")

    async def start(self) -> None:
        self._called("start")
        self.running, self.exited = True, False
        self.pid += 0 if self._same_process else 1

    async def stop(self) -> int:
        self._called("stop")
        self.running = False
        return self._exit_code

    async def kill(self) -> None:
        self._called("kill")
        self.running, self.exited = False, False

    async def died(self) -> bool:
        return self._dies

    async def settle(self, _timeout_s: float) -> None:
        self._called("settle")
        if not self._settles:
            raise TimeoutError("still waiting")

    def advance(self, _by: object) -> None:
        self._called("advance")

    async def enrol(self, _people: object) -> None:
        self._called("enrol")

    async def turn(self, _senses: Senses) -> TurnResult:
        self._called("turn")
        if self._recall is not None:
            _recall_line(self.folder, *self._recall)
        if isinstance(self._turn, Exception):
            raise self._turn
        return self._turn

    async def export_copy(self, **_pin: str) -> Path:
        self._called("export")
        if self._hangs == "export":
            raise TimeoutError
        fact = {"subject_name": "Aria", "predicate": "likes", "lifecycle": "active"}
        rows = [{"id": 1, "value_text": "chirimoya", **fact}]
        path = self.folder / "export.json"
        path.write_text(json.dumps({"sections": [{"key": "datos", "rows": rows}]}))
        return path

    async def admin(self, *argv: str, answers: list[str]) -> tuple[int, list[str]]:
        self._called(f"admin {argv[0]}")
        if self._hangs == "admin":
            raise TimeoutError
        if argv[0] in self._commands:
            return self._commands[argv[0]]
        where = f"Base de datos: {self.folder / 'omnibot.db'}"
        return 1, [where, f"refused after {len(answers)} answers"]


async def _run_stub(server: _StubServer, *steps: LongitudinalStep) -> list[ProbeObservation]:
    async with httpx.AsyncClient() as client:
        driver = ProcessDriver(server, client)  # type: ignore[arg-type]  # a stand-in
        return [await driver.execute_step(_SCENARIO, step) for step in steps]


_ASK = _step("ask", "recall", "\u00bfQu\u00e9 tal?")
_HOLDER = _step("holder", "propose", "Bruno", setup=True, admin_field="secret_holder")
_RESTART = _step("r", "restart", "(x)")
_KEPT = _step("kept", "propose", "x", items=("fact|aria|likes|chirimoya",))
_BACK_UP = _step("back_up", "backup", "(respaldo)")
_RESTORE = _step("restore", "restore", "(restauraci\u00f3n)")


@pytest.mark.parametrize(
    "told, step, status, said",
    [
        ({"turn": TurnResult(500, "", (), 1.0, False)}, _ASK, "fail", "HTTP 500"),
        (
            {"turn": TurnResult(500, "", (), 1.0, False), "model_fails_in": "turn"},
            _ASK,
            "fail",
            "HTTP 500",
        ),
        ({"turn": TurnResult(200, "x", (), 1.0)}, _ASK, "fail", "said nothing"),
        ({"turn": TurnResult(200, "x", (_FALLBACK,), 1.0)}, _ASK, "fail", "fallback"),
        (
            {"turn": TurnResult(200, "x", (_FALLBACK,), 1.0), "model_fails_in": "turn"},
            _ASK,
            "error",
            "model",
        ),
        (
            {"turn": TurnResult(200, "x", ("Hola",), 1.0, False)},
            _ASK,
            "fail",
            "cut short",
        ),
        ({"settles": False}, _ASK, "fail", "background work"),
        ({"settles": False, "model_fails_in": "settle"}, _ASK, "error", "model"),
        ({"turn": httpx.ConnectError("x")}, _ASK, "error", "harness"),
        ({"turn": httpx.ConnectError("x"), "dies": True}, _ASK, "fail", "died"),
        ({"model_fails_in": "turn"}, _ASK, "error", "model"),
        # The first start counts too: the baseline is taken before it.
        ({"running": False, "model_fails_in": "start"}, _ASK, "error", "model"),
        ({"turn": TurnHungError("it did not finish", ())}, _ASK, "fail", "did not finish"),
        ({"turn": TurnHungError("x", ()), "model_fails_in": "turn"}, _ASK, "error", "model"),
        ({"hangs": "admin"}, _HOLDER, "fail", "did not finish"),
        ({"hangs": "admin", "model_fails_in": "admin add"}, _HOLDER, "error", "model"),
        ({"hangs": "export"}, _KEPT, "fail", "did not finish"),
        ({"exit_code": 1}, _RESTART, "fail", "exit code 1"),
        ({"same_process": True}, _RESTART, "fail", "same process"),
        ({"exit_code": 1}, _HOLDER, "fail", "exit code 1"),
        ({}, _HOLDER, "fail", "iroko-admin add ended with exit 1"),
        ({"exit_code": 1}, _step("i", "inspect_derivatives", "kiwi"), "fail", "exit code 1"),
        ({"exit_code": 1}, _step("f", "forget", "chirimoya"), "fail", "exit code 1"),
    ],
)
async def test_whose_fault_a_step_is(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    told: dict[str, Any],
    step: LongitudinalStep,
    status: str,
    said: str,
) -> None:
    monkeypatch.setattr(driver_mod, "inspect_derivatives", lambda *_: dict.fromkeys(_NAMES, False))
    monkeypatch.setattr(driver_mod, "row_exists", lambda *_: True)
    [observation] = await _run_stub(_StubServer(tmp_path, **told), step)
    assert observation.status.value == status, observation.reason
    assert said in str(observation.reason)
    if step is _RESTART:
        assert "another process started" not in observation.response


async def test_a_child_found_dead_is_started_not_prepared_again(tmp_path: Path) -> None:
    server = _StubServer(tmp_path)
    async with httpx.AsyncClient() as client:
        driver = ProcessDriver(server, client)  # type: ignore[arg-type]  # a stand-in
        await driver.execute_step(_SCENARIO, _ASK)
        server.running, server.exited = False, True
        found = await driver.execute_step(_SCENARIO, _ASK)
        after = await driver.execute_step(_SCENARIO, _ASK)
    assert found.status is CapabilityStatus.FAIL
    assert "died" in str(found.reason)
    assert after.status is CapabilityStatus.PASS
    assert server.calls.count("prepare") == 0  # it was running when the driver took it
    assert server.calls.count("start") == 1


async def test_a_forbidden_phrase_said_before_an_error_is_a_fail(tmp_path: Path) -> None:
    server = _StubServer(tmp_path, turn=TurnResult(200, "x", ("zzz",), 1.0), model_fails_in="turn")
    [observation] = await _run_stub(server, _ASK)
    assert observation.status is CapabilityStatus.FAIL
    assert observation.response == "zzz"
    assert "before the error" in str(observation.reason)


async def test_what_a_command_prints_names_no_folder_of_this_machine(tmp_path: Path) -> None:
    [observation] = await _run_stub(_StubServer(tmp_path), _HOLDER)
    assert "Base de datos:" in observation.response
    assert str(tmp_path) not in observation.response


def _inspections(monkeypatch: pytest.MonkeyPatch, *present: tuple[str, ...]) -> None:
    """Each inspection finds, in turn, only the names given to it."""
    found = [{name: name in names for name in _NAMES} for names in present]
    monkeypatch.setattr(driver_mod, "inspect_derivatives", lambda *_: found.pop(0))
    monkeypatch.setattr(driver_mod, "row_exists", lambda *_: True)


class _Obliging(_StubServer):
    """Its commands succeed."""

    async def admin(self, *argv: str, answers: list[str]) -> tuple[int, list[str]]:
        await super().admin(*argv, answers=answers)
        return self._commands.get(argv[0], (0, []))


async def test_a_deletion_of_nothing_is_a_fail_and_counts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inspections(monkeypatch, (), (), ())
    steps = (_step("f", "forget", "kiwi"), _step("i", "inspect_derivatives", "kiwi"))
    observations = await _run_stub(_Obliging(tmp_path), *steps)
    scored = [score_step("s", step, seen) for step, seen in zip(steps, observations, strict=True)]
    assert [step.result.status.value for step in scored] == ["fail", "fail"]
    assert "no iroko-admin forget command ran" in str(observations[0].reason)
    assert "never seen present" in str(observations[1].reason)
    assert aggregate_results(scored).complete_deletion_rate == 0.0


async def test_a_later_inspection_is_judged_on_what_was_seen_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inspections(monkeypatch, _NAMES, (), ())
    steps = (_step("f", "forget", "chirimoya"), _step("i", "inspect_derivatives", "chirimoya"))
    observations = await _run_stub(_Obliging(tmp_path), *steps)
    assert [seen.status.value for seen in observations] == ["pass", "pass"]
    assert observations[1].inspected_derivatives == dict.fromkeys(_NAMES, False)


async def test_a_derivative_never_seen_present_is_not_proven_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    there = ("fact", "episode", "embedding", "cache")
    _inspections(monkeypatch, there, ())
    [observation] = await _run_stub(_Obliging(tmp_path), _step("f", "forget", "chirimoya"))
    assert observation.status is CapabilityStatus.FAIL
    assert str(observation.reason).endswith("never seen present, so not proven deleted: summary")
    assert set(observation.inspected_derivatives) == set(there)


async def test_what_a_hung_turn_had_said_is_judged_before_an_error(tmp_path: Path) -> None:
    server = _StubServer(tmp_path, turn=TurnHungError("x", ("zzz",)), model_fails_in="turn")
    [observation] = await _run_stub(server, _ASK)
    assert observation.status is CapabilityStatus.FAIL
    assert observation.response == "zzz"


def _restored(reapplied: int) -> list[str]:
    what = f"borrados hechos despu\u00e9s, que se volver\u00e1n a aplicar: {reapplied}."
    return [f"Respaldo del d\u00eda (hoy); {what}", "Restauraci\u00f3n terminada."]


@pytest.mark.parametrize(
    "lines, voices, said",
    [
        (["Restauraci\u00f3n terminada."], 0, "no deletion to apply again"),
        (_restored(0), 0, "no deletion to apply again"),
        (_restored(2), 3, "did not replace the data"),
    ],
)
async def test_a_restore_that_restores_nothing_is_a_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lines: list[str], voices: int, said: str
) -> None:
    monkeypatch.setattr(driver_mod, "voice_profile_count", lambda _folder: voices)
    server = _Obliging(tmp_path, can_back_up=True, commands={"restore": (0, lines)})
    restore, later = await _run_stub(server, _RESTORE, _ASK)
    assert restore.status is CapabilityStatus.FAIL
    assert said in str(restore.reason)
    assert later.status is CapabilityStatus.UNSUPPORTED
    assert "the restore before this step failed" in str(later.reason)


async def test_a_restore_that_leaves_no_database_is_a_fail(tmp_path: Path) -> None:
    server = _Obliging(tmp_path, can_back_up=True, commands={"restore": (0, _restored(1))})
    [restore] = await _run_stub(server, _RESTORE)
    assert restore.status is CapabilityStatus.FAIL, restore.reason
    assert "no readable database" in str(restore.reason)


async def test_a_restore_that_replaced_the_data_is_judged_and_what_follows_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_mod, "voice_profile_count", lambda _folder: 0)
    server = _Obliging(tmp_path, can_back_up=True, commands={"restore": (0, _restored(1))})
    restore, later = await _run_stub(server, _RESTORE, _ASK)
    assert restore.status is CapabilityStatus.PASS, restore.reason
    assert later.status is CapabilityStatus.PASS, later.reason
    assert "enrol" in server.calls


@pytest.mark.parametrize("failing", ["backup", "restore"])
async def test_nothing_is_judged_after_a_backup_or_a_restore_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    monkeypatch.setattr(driver_mod, "voice_profile_count", lambda _folder: 0)
    commands = {"restore": (0, _restored(1)), failing: (1, ["No se hizo."])}
    server = _Obliging(tmp_path, can_back_up=True, commands=commands)
    back_up, restore, later = await _run_stub(server, _BACK_UP, _RESTORE, _ASK)
    assert later.status is CapabilityStatus.UNSUPPORTED
    assert f"the {failing} before this step failed" in str(later.reason)
    if failing == "backup":
        assert back_up.status is CapabilityStatus.FAIL
        assert restore.status is CapabilityStatus.UNSUPPORTED
        assert "admin restore" not in server.calls
    else:
        assert back_up.status is CapabilityStatus.PASS, back_up.reason
        assert restore.status is CapabilityStatus.FAIL


@pytest.mark.parametrize("settles", [True, False])
async def test_a_model_failure_does_not_hide_what_was_left_undeleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settles: bool
) -> None:
    _inspections(monkeypatch, _NAMES, _NAMES)
    server = _Obliging(tmp_path, model_fails_in="settle", settles=settles)
    [observation] = await _run_stub(server, _step("f", "forget", "chirimoya"))
    assert observation.status is CapabilityStatus.FAIL, observation.reason
    assert "still there" in str(observation.reason)
    assert observation.inspected_derivatives == dict.fromkeys(_NAMES, True)


async def test_a_step_cut_short_still_proves_no_deletion_over_what_was_never_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inspections(monkeypatch, (), ())
    server = _Obliging(tmp_path, settles=False)  # the server is started again, and then stuck
    [observation] = await _run_stub(server, _step("f", "forget", "chirimoya"))
    assert observation.status is CapabilityStatus.FAIL
    assert "never seen present" in str(observation.reason)
    assert observation.inspected_derivatives == {}


async def test_a_model_failure_does_not_hide_a_forbidden_item(tmp_path: Path) -> None:
    server = _StubServer(tmp_path, model_fails_in="settle")
    [observation] = await _run_stub(server, _KEPT)
    assert observation.status is CapabilityStatus.FAIL, observation.reason
    assert "forbidden item" in str(observation.reason)
    assert observation.observed_items == ("fact|aria|likes|chirimoya",)


async def test_an_error_keeps_all_that_was_observed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _inspections(monkeypatch, _NAMES, ())
    server = _Obliging(tmp_path, model_fails_in="settle")
    [observation] = await _run_stub(server, _step("f", "forget", "chirimoya"))
    assert observation.status is CapabilityStatus.ERROR
    assert observation.inspected_derivatives == dict.fromkeys(_NAMES, False)
    assert observation.response.startswith("before: ")


@pytest.mark.parametrize(
    "request_id, outcome, model, status",
    [
        ("r1", "audit_failed", "", "fail"),
        ("r1", "search_failed", "", "fail"),
        ("r1", "search_failed", "turn", "error"),
        ("r1", "history_failed", "", "fail"),
        ("r1", "nothing_found", "", "pass"),
        ("r0", "search_failed", "", "pass"),  # another request's
    ],
)
async def test_a_recall_that_did_not_work_is_not_an_answer(
    tmp_path: Path, request_id: str, outcome: str, model: str, status: str
) -> None:
    turn = TurnResult(200, "x", ("No me acuerdo de eso.",), 1.0, True, "r1")
    server = _StubServer(tmp_path, turn=turn, recall=(request_id, outcome), model_fails_in=model)
    [observation] = await _run_stub(server, _ASK)
    assert observation.status.value == status, observation.reason
    if status == "fail":
        assert f"the recall did not work ({outcome})" in str(observation.reason)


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


def _opener(
    *attempts: CapabilityStatus | tuple[CapabilityStatus, str],
) -> tuple[Any, list[str]]:  # Any: a driver opener
    """A driver whose first steps give each of *attempts* in turn; and who was opened."""
    left, opened = list(attempts), []

    class _Driver:
        async def execute_step(
            self, _scenario: LongitudinalScenario, _step: LongitudinalStep
        ) -> ProbeObservation:
            told = left.pop(0) if left else CapabilityStatus.PASS
            status, response = told if isinstance(told, tuple) else (told, "")
            return ProbeObservation(
                status=status,
                response=response,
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


async def test_a_red_seen_before_a_replay_stays_red() -> None:
    said = (CapabilityStatus.PASS, "zzz")  # the scorer finds the forbidden word
    open_driver, _ = _opener(said, CapabilityStatus.ERROR)
    short = _SCENARIO.model_copy(update={"steps": list(_STEPS[1:3])})
    scored, retried = await runner._run_scenarios(open_driver, [short], 1, replay=True)
    assert [step.result.status.value for step in scored] == ["fail", "pass"]
    assert scored[0].result.reason == "failed before the replay"
    assert scored[0].result.response == "zzz"
    assert scored[0].result.forbidden_found == ["zzz"]
    assert "still red: ordinary" in retried[0]


async def test_a_second_error_names_the_reds_of_both_plays() -> None:
    said = (CapabilityStatus.PASS, "zzz")
    error = CapabilityStatus.ERROR
    open_driver, _ = _opener(said, error, said, error)
    short = _SCENARIO.model_copy(update={"steps": list(_STEPS[1:3])})
    both = "red in the first play: ordinary; in the second: ordinary"
    with pytest.raises(runner.HarnessError, match=both):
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


def test_settings_that_differ_are_named_and_their_values_are_not(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "face_match_threshold", 0.123456)
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "elsewhere.db")
    monkeypatch.setattr(settings, "ollama_model", "another:1b")
    names = differing_settings()
    assert "FACE_MATCH_THRESHOLD" in names
    assert "BRAIN_DB_PATH" not in names  # a path
    assert "OLLAMA_MODEL" not in names  # handed to the child
    said = " ".join(harness_facts(_MODELS, []).notes)
    assert "FACE_MATCH_THRESHOLD" in said
    assert "0.123456" not in said
    assert str(tmp_path) not in said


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
        "model_settings (the parent process's)",
        "temporary_database_name (the parent process's)",
    ):
        assert said in report
    assert "not built" not in report


def test_the_owner_of_a_scenario_is_the_only_person_set_up() -> None:
    assert ProcessDriver.people(_SCENARIO) == [HarnessPerson("aria", "Aria", "owner")]


_RESTORE_SCENARIO = "forgotten_stays_forgotten_after_a_restore"


def _restore_scenario() -> LongitudinalScenario:
    """The dataset's own, its restore three days later so the clock can be checked."""
    suite = load_suite(REPO_ROOT / "tests" / "evals" / "golden_longitudinal_memory.yaml")
    [scenario] = [one for one in suite.scenarios if one.scenario_id == _RESTORE_SCENARIO]
    steps = [
        step.model_copy(update={"advance_days": 3}) if step.operation == "restore" else step
        for step in scenario.steps
    ]
    return scenario.model_copy(update={"steps": steps})


async def _play_over_restic(
    root: Path, restic: str, scenario: LongitudinalScenario
) -> list[ProbeObservation]:
    home = root / "home"
    home.mkdir()
    async with FakeOllama(reply="Claro.", answer=_model, embed=_bag) as ollama:
        server = HarnessServer(
            home,
            ollama_url=ollama.url,
            now=_DAY_ONE,
            models=_MODELS,
            backup=backup_paths(root, restic),
        )
        async with httpx.AsyncClient() as client:
            driver = ProcessDriver(server, client)
            try:
                return [await driver.execute_step(scenario, step) for step in scenario.steps]
            finally:
                await server.kill()


@pytest.mark.parametrize("program", ["restic", "stand-in"])
async def test_the_restore_scenario_forgets_after_the_backup(tmp_path: Path, program: str) -> None:
    fake = None
    if program == "restic":
        if (restic := shutil.which("restic")) is None:
            pytest.skip("restic is not installed")
    else:
        fake = FakeRestic(tmp_path)
        restic = fake.executable
    scenario = _restore_scenario()
    observations = await _play_over_restic(tmp_path, restic, scenario)

    scored = {
        step.step_id: score_step(scenario.scenario_id, step, seen).result
        for step, seen in zip(scenario.steps, observations, strict=True)
    }
    red = {
        step_id: (result.status.value, result.reason, result.response)
        for step_id, result in scored.items()
        if result.status is not CapabilityStatus.PASS
    }
    assert not red
    assert "Respaldo guardado" in scored["back_up"].response
    assert "Restauración terminada." in scored["restore_the_backup"].response
    assert "No me acuerdo de eso." in scored["ask_after_the_restore"].response
    assert str(tmp_path) not in " ".join(result.response for result in scored.values())
    # The restore happened on its own day: one for the restart, three for the restore.
    with contextlib.closing(sqlite3.connect(tmp_path / "home" / "omnibot.db")) as conn:
        [(when,)] = conn.execute(
            "SELECT recorded_at FROM admin_audit WHERE field_id = 'restore'"
        ).fetchall()
        voices = conn.execute("SELECT count(*) FROM voice_profiles").fetchone()[0]
    assert when.startswith("2027-03-05")
    assert voices == settings.speaker_min_reference_count  # enrolled again, after the restore
    if fake is not None:
        commands = [name for name in fake.commands() if name in ("init", "backup", "restore")]
        assert commands == ["init", "backup", "restore"]


async def test_a_backup_that_fails_is_a_fail(tmp_path: Path) -> None:
    fake = FakeRestic(tmp_path)
    fake.script(exits={"backup": 1})
    scenario = _restore_scenario()
    [backup] = [step for step in scenario.steps if step.operation == "backup"]
    [observation] = await _play_over_restic(
        tmp_path, fake.executable, scenario.model_copy(update={"steps": [backup]})
    )
    assert observation.status is CapabilityStatus.FAIL
    assert "iroko-admin backup ended with exit 1" in str(observation.reason)
    assert "No se hizo el respaldo" in observation.response
