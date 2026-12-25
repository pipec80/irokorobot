"""Import-graph guards (Plan 0050): standalone imports and a pure cognitive core."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

# `process`: the probe imports every module in a child with a time limit; beside eight workers it
# passed that limit (20 s alone, over 120 s there).
pytestmark = [pytest.mark.integration, pytest.mark.process]

_STANDALONE_PROBE = textwrap.dedent(
    """
    import importlib
    import pathlib
    import sys

    import server

    root = pathlib.Path(server.__file__).parent
    names = sorted(
        ".".join(("server", *path.relative_to(root).with_suffix("").parts)).removesuffix(
            ".__init__"
        )
        for path in root.rglob("*.py")
    )
    for name in names:
        for loaded in [m for m in sys.modules if m == "server" or m.startswith("server.")]:
            del sys.modules[loaded]
        try:
            importlib.import_module(name)
        except ImportError as exc:
            print(f"{name}: {exc}")
    """
)

_PURE_CORE_PROBE = textwrap.dedent(
    """
    import sys

    import server.cognition
    import server.cognition.controller
    import server.cognition.contact_answers
    import server.cognition.contact_questions

    # The neutral text keys (ADR 0024 decision 12) are shared by the core and memory on purpose:
    # a leaf of the standard library only, which a unit test pins. The secret words (Plan 0079
    # D-2) are shared by the core and the recall classifier: a leaf over the text keys only. The
    # spoken units (Plan 0092 review fix) are shared by the core's voice and the memory's lexical
    # search: a leaf of the standard library only, which a unit test pins.
    shared = {"server.text_keys", "server.secret_values", "server.spoken_units"}
    for name in sorted(sys.modules):
        outside_core = (
            name.startswith("server.")
            and not name.startswith("server.cognition")
            and name not in shared
        )
        if outside_core or name in {"aiosqlite", "fastapi", "httpx"}:
            print(name)
    """
)


def _run_probe(code: str, cwd: Path) -> str:
    """Run one probe in a fresh interpreter, away from the developer's `.env`."""
    completed = subprocess.run(  # noqa: S603 — fixed interpreter and literal probe, no input
        [sys.executable, "-c", code],
        cwd=cwd,
        env={**os.environ, "LOG_TO_FILE": "false"},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return completed.stdout.strip()


def test_every_server_module_imports_standalone(tmp_path: Path) -> None:
    """No server module may depend on another module having been imported first."""
    assert _run_probe(_STANDALONE_PROBE, tmp_path) == ""


def test_cognitive_core_imports_no_storage_http_or_adapter_module(tmp_path: Path) -> None:
    """The controller and domain vocabulary load without SQLite, FastAPI or httpx."""
    assert _run_probe(_PURE_CORE_PROBE, tmp_path) == ""
