"""A stand-in for restic (Plan 0097): it records how it was started and exits as told.

It also keeps a small repository in a folder (``init``, ``cat config``, ``backup``, ``snapshots``,
``restore``, ``check``) with restic's own exit codes and JSON shapes, so a test can back up and
restore without the real program. ``FakeRestic`` writes a launcher in a temporary folder that
starts this file with the running interpreter: a ``.cmd`` on Windows, a shell script elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

_SCRIPT: Final = "script.json"
_CALLS: Final = "calls.jsonl"
_SNAPSHOT: Final = "snapshot.json"
# Flags of the command line that take a value.
_VALUED: Final = frozenset({"--tag", "--host", "--target"})
# The only RESTIC_* variables whose value is a path, never a secret.
_RECORDED_VALUES: Final = ("RESTIC_REPOSITORY", "RESTIC_PASSWORD_FILE")


@dataclass(frozen=True)
class Call:
    """One start of the fake: its arguments and the variables it was given."""

    args: tuple[str, ...]
    env_names: frozenset[str]
    restic_values: dict[str, str]

    @property
    def command(self) -> str:
        """The restic command: the first argument that is not a flag."""
        return next(arg for arg in self.args if not arg.startswith("--"))


class FakeRestic:
    """The test's side: the launcher to run, what it must answer and what it was asked."""

    def __init__(self, folder: Path) -> None:
        """Write the launcher and an empty script under ``folder``.

        Args:
            folder: A temporary folder of the test.
        """
        self._state = folder / "fake-restic"
        self._state.mkdir(parents=True)
        self._script: dict[str, Any] = {}
        self.script()
        command = f'"{sys.executable}" "{Path(__file__).resolve()}" "{self._state}"'
        if sys.platform == "win32":
            launcher = self._state / "restic.cmd"
            launcher.write_text(f"@echo off\r\n{command} %*\r\n", encoding="utf-8", newline="")
        else:
            launcher = self._state / "restic"
            launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
            launcher.chmod(0o755)
        self.executable = str(launcher)

    def script(self, **answers: object) -> None:
        """Set what the fake answers, on top of what was set before.

        Args:
            **answers: ``exits`` (command to exit code), ``says`` (text printed when an exit is
                scripted), ``version_output``, ``sleep_s`` and ``sleep_on`` (the only command
                that sleeps; all of them when unset).
        """
        self._script.update(answers)
        (self._state / _SCRIPT).write_text(json.dumps(self._script), encoding="utf-8")

    def calls(self) -> list[Call]:
        """Every start so far, in order."""
        path = self._state / _CALLS
        if not path.is_file():
            return []
        return [
            Call(tuple(raw["args"]), frozenset(raw["env_names"]), raw["restic_values"])
            for raw in map(json.loads, path.read_text(encoding="utf-8").splitlines())
        ]

    def commands(self) -> list[str]:
        """The restic command of every start, in order."""
        return [call.command for call in self.calls()]


def _record(state: Path, args: Sequence[str]) -> None:
    line = {
        "args": list(args),
        "env_names": sorted(os.environ),
        "restic_values": {
            name: os.environ[name] for name in _RECORDED_VALUES if name in os.environ
        },
    }
    with (state / _CALLS).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


def _say(message: object) -> None:
    sys.stdout.write(json.dumps(message) + "\n")


def _mirrored(path: Path) -> Path:
    """A full path as restic stores it: ``C:\\a`` comes back as ``C/a``, ``/a`` as ``a``."""
    drive = (path.drive.rstrip(":"),) if path.drive else ()
    return Path(*drive, *path.parts[1:])


def _snapshots(repository: Path) -> list[dict[str, Any]]:
    found = (repository / "snapshots").glob(f"*/{_SNAPSHOT}")
    listed = [json.loads(path.read_text(encoding="utf-8")) for path in found]
    return sorted(listed, key=lambda entry: entry["time"])


def _backup(repository: Path, sources: Sequence[str]) -> int:
    number = len(_snapshots(repository))
    snapshot_id = hashlib.sha256(str(number).encode()).hexdigest()
    folder = repository / "snapshots" / snapshot_id
    for source in map(Path, sources):
        target = folder / "tree" / _mirrored(source)
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    folder.mkdir(parents=True, exist_ok=True)
    entry = {
        "id": snapshot_id,
        # Nine fraction digits and an offset, as restic writes them.
        "time": f"2026-12-24T10:{number:02d}:00.123456789-03:00",
        "paths": list(sources),
    }
    (folder / _SNAPSHOT).write_text(json.dumps(entry), encoding="utf-8")
    _say({"message_type": "status", "percent_done": 1})
    _say({"message_type": "summary", "snapshot_id": snapshot_id})
    return 0


def _restore(repository: Path, wanted: str, target: Path) -> int:
    matching = [entry["id"] for entry in _snapshots(repository) if entry["id"].startswith(wanted)]
    if wanted == "latest":
        matching = [entry["id"] for entry in _snapshots(repository)][-1:]
    if not matching:
        return 1
    shutil.copytree(repository / "snapshots" / matching[0] / "tree", target, dirs_exist_ok=True)
    return 0


def _plain(args: Sequence[str]) -> list[str]:
    """The arguments that are neither a flag nor a flag's value."""
    return [
        arg
        for index, arg in enumerate(args)
        if not arg.startswith("--") and (index == 0 or args[index - 1] not in _VALUED)
    ]


def _repository_command(args: Sequence[str]) -> int:
    repository = Path(os.environ["RESTIC_REPOSITORY"])
    command, *rest = _plain(args)
    if command == "init":
        if (repository / "config").exists():
            return 1
        repository.mkdir(parents=True, exist_ok=True)
        (repository / "config").write_text("{}", encoding="utf-8")
        _say({"message_type": "initialized"})
        return 0
    if not (repository / "config").exists():
        return 10
    if command == "backup":
        return _backup(repository, rest)
    if command == "restore":
        return _restore(repository, rest[0], Path(args[list(args).index("--target") + 1]))
    if command == "snapshots":
        _say(_snapshots(repository))
    elif command == "cat":
        _say({})
    return 0


def main(argv: Sequence[str]) -> int:
    """Play one restic command; ``argv`` is the state folder, then restic's own arguments."""
    state, args = Path(argv[0]), list(argv[1:])
    _record(state, args)
    script = json.loads((state / _SCRIPT).read_text(encoding="utf-8"))
    command = _plain(args)[0]
    if script.get("sleep_on") in (None, command):
        time.sleep(script.get("sleep_s", 0))
    code = script.get("exits", {}).get(command)
    if code is not None:
        said = script.get("says", "")
        sys.stdout.write(said + "\n")
        sys.stderr.write(f"Fatal: {said}\n")
        return int(code)
    if command == "version":
        sys.stdout.write(script.get("version_output", "restic 0.17.1 compiled with go1.23.1\n"))
        return 0
    return _repository_command(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
