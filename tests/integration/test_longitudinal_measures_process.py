"""The health measures over a real server in a child process (Plan 0097 Task 11).

The rest of their tests write the log themselves (``tests/unit/test_longitudinal_measures.py``);
here the request ids, the log and the database are the ones a server leaves. A stand-in model.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import httpx
import pytest

from scripts.harness_process import HarnessServer
from scripts.longitudinal_eval_models import CapabilityStatus
from scripts.longitudinal_eval_process_driver import ProcessDriver
from scripts.longitudinal_eval_scoring import score_step
from tests.integration import test_longitudinal_process_driver as story
from tests.support.fake_ollama import FakeOllama

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.process]


async def test_a_real_server_is_measured_from_what_it_left(tmp_path: Path) -> None:
    steps = {step.step_id: step for step in story._STEPS}
    # Once confirmed, the export no longer says who asserted the taste: not this test's matter.
    names_it = {"required_any": [["chirimoya"]], "expected_provenance": {}}
    when = steps["when"]
    when = when.model_copy(update={"expected": when.expected.model_copy(update=names_it)})
    told = [steps["learn"], steps["ordinary"], steps["confirm"], steps["restart"]]
    played = [*told, when, steps["face_only"], steps["forget"]]
    scenario = story._SCENARIO.model_copy(update={"steps": played})
    async with (
        FakeOllama(reply="Claro.", answer=story._model, embed=story._bag) as ollama,
        httpx.AsyncClient() as client,
    ):
        server = HarnessServer(
            tmp_path, ollama_url=ollama.url, now=story._DAY_ONE, models=story._MODELS
        )
        driver = ProcessDriver(server, client)
        try:
            scored = []
            for step in played:
                observation = await driver.execute_step(scenario, step)
                scored.append(score_step(scenario.scenario_id, step, observation))
            health = await driver.health(scenario, scored)
        finally:
            await server.kill()

    assert health is not None
    assert health.measured
    results = [step.result for step in scored]
    assert [r for r in results if r.status is not CapabilityStatus.PASS] == []
    assert (health.said, health.stored) == (4, 4)  # two were forgotten since, by the owner
    assert (health.asked, health.named) == (1, 1)
    assert not any(health.faults.values()), health.faults
    assert (health.left, health.inspected) == (0, 5)
    assert len(health.capture_ms) == 4
    assert len(health.retrieval_ms) == 1
    assert len(health.to_episode_s) >= 1
    assert all(0 <= seconds < 60 for seconds in health.to_episode_s)
    if sys.platform == "win32":  # the sampler is PowerShell's
        assert health.memory_mb is not None
        assert health.memory_mb > 50
