"""The harness child never opens what is the household's (Plan 0097 D-8).

Every folder here is invented. No child is ever started on a real folder: the repository's own
paths are only given to the function that judges them.
"""

import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest
from server.settings import Settings

from scripts.harness_process import REPO_ROOT, HarnessServer, child_environment, spawn_child
from scripts.harness_protocol import (
    COMPRESSED_CADENCES,
    REDIRECTED_SETTINGS,
    REPLACED_SENSES,
    SWITCHES_ON,
    folder_refusal,
)

pytestmark = [pytest.mark.integration, pytest.mark.process]

_NOWHERE = ("--ollama-url", "http://127.0.0.1:9", "--port", "9")


async def exit_of(folder: Path, mode: str) -> int:
    """Run the child to its end, with nothing to read."""
    child = await spawn_child(folder, mode, *_NOWHERE)
    try:
        return await asyncio.wait_for(child.wait(), timeout=60)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_a_folder_with_an_env_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("MEMORY_ENABLED=false\n", encoding="utf-8")
    assert await exit_of(tmp_path, "admin") == 2
    with pytest.raises(ValueError, match=r"\.env"):
        HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")


async def test_prepare_refuses_a_database_that_already_exists(tmp_path: Path) -> None:
    (tmp_path / "omnibot.db").write_bytes(b"somebody's data")
    assert await exit_of(tmp_path, "prepare") == 2
    assert (tmp_path / "omnibot.db").read_bytes() == b"somebody's data"


@pytest.mark.parametrize("folder", [REPO_ROOT, REPO_ROOT / "data", REPO_ROOT / "data" / "bench"])
def test_the_parent_refuses_the_repository_and_its_data(folder: Path) -> None:
    with pytest.raises(ValueError, match="repository"):
        HarnessServer(folder, ollama_url="http://127.0.0.1:9")


def test_the_judge_of_folders(tmp_path: Path) -> None:
    def judged(folder: Path, database: Path | None = None) -> str | None:
        return folder_refusal(folder, database or folder / "omnibot.db")

    assert judged(tmp_path) is None
    assert "repository" in str(judged(REPO_ROOT / "server" / ".." / "data"))  # resolved first
    # A folder above the repository cannot reach the household's database either.
    assert "repository" in str(judged(REPO_ROOT.parent, REPO_ROOT / "data" / "omnibot.db"))
    assert "outside" in str(judged(tmp_path, tmp_path.parent / "omnibot.db"))


_PROBE = """
import json, os, sys
from pathlib import Path
from scripts import harness_server

folder = Path(sys.argv[1])
args = harness_server._arguments(
    ["serve", "--folder", str(folder), "--ollama-url", "http://127.0.0.1:9", "--port", "9",
     *sys.argv[2:]]
)
before_environment = dict(os.environ)
harness_server._configure(args, folder)
changed = sorted(n for n, v in os.environ.items() if before_environment.get(n) != v)

import server.main

def snapshot():
    return {
        f"{name}.{attribute}": id(value)
        for name, module in list(sys.modules.items())
        if name == "server" or name.startswith("server.")
        for attribute, value in list(vars(module).items())
    }

before = snapshot()
harness_server._replace_senses(folder)
after = snapshot()
replaced = sorted(name for name, identity in before.items() if after[name] != identity)
parent = "scripts.harness_process" in sys.modules
print(json.dumps({"changed": changed, "replaced": replaced, "parent": parent}))
"""


@pytest.mark.parametrize("flags", [(), ("--product-cadences",)])
def test_the_protocol_names_all_the_child_replaces_and_changes(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    completed = subprocess.run(  # noqa: S603 -- this interpreter and a literal probe
        [sys.executable, "-c", _PROBE, str(tmp_path), *flags],
        cwd=tmp_path,
        env=child_environment(),
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        check=True,
    )
    seen = json.loads(completed.stdout.splitlines()[-1])
    compressed = () if flags else tuple(c.setting for c in COMPRESSED_CADENCES)
    assert not seen["parent"]  # the child shares the protocol, not the parent's module
    assert seen["replaced"] == sorted(REPLACED_SENSES)
    assert seen["changed"] == sorted((*REDIRECTED_SETTINGS, *SWITCHES_ON, *compressed))


def test_the_product_cadences_are_the_settings_defaults() -> None:
    assert {c.setting: (c.used, c.product) for c in COMPRESSED_CADENCES} == {
        "CONVERSATION_JOB_INTERVAL_S": (
            1,
            Settings.model_fields["conversation_job_interval_s"].default,
        ),
        "DOCUMENT_QUEUE_QUIET_S": (1, Settings.model_fields["document_queue_quiet_s"].default),
    }


_HOLD_PROBE = """
import json, sys, threading, time
from pathlib import Path
from scripts import harness_server

raised = []
harness_server._thread.interrupt_main = raised.append
folder = Path(sys.argv[1])
harness_server._listen_for_ctrl_c(folder)
request = folder / "ctrl-c"
with request.open("w"):  # as the parent's `touch()` holds it
    time.sleep(0.5)
    held = len(raised)
time.sleep(0.5)
listening = any(t.name == "harness-ctrl-c" and t.is_alive() for t in threading.enumerate())
seen = {"held": held, "released": len(raised), "left": request.exists(), "listening": listening}
print(json.dumps(seen))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to remove a held file")
def test_a_request_the_parent_still_holds_is_taken_later(tmp_path: Path) -> None:
    completed = subprocess.run(  # noqa: S603 -- this interpreter and a literal probe
        [sys.executable, "-c", _HOLD_PROBE, str(tmp_path)],
        cwd=tmp_path,
        env=child_environment(),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    assert json.loads(completed.stdout.splitlines()[-1]) == {
        "held": 0,  # no Ctrl+C before the request is really taken
        "released": 1,
        "left": False,
        "listening": True,
    }
