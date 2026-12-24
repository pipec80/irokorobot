"""The real server in a child process, driven from outside (Plan 0097 D-8).

The parent side: it prepares the people, starts and stops the child, posts turns as the robot
does and reads the database beside it. The child (``scripts/harness_server.py``) is the product's
own start with only the senses replaced. What the senses report for a turn travels to it in
``senses.json`` and what the synthesizer received comes back in ``spoken.jsonl``, both in the
harness folder. Turns are sequential: one ``senses.json`` at a time.

Audio contract of the WAV posted: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

from array import array
import asyncio
import contextlib
from dataclasses import asdict, dataclass
from http import HTTPStatus
import io
import json
import math
import os
from pathlib import Path
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, Final, Literal
from uuid import uuid4
import wave
import zlib

import httpx

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
SENSES_FILE: Final = "senses.json"
SPOKEN_FILE: Final = "spoken.jsonl"
DATABASE_NAME: Final = "omnibot.db"
SAMPLE_RATE: Final = 16_000
#: The real server's port: the harness never takes it.
_REAL_PORT: Final = 8000
#: The child's console: both streams, in a file, so a full pipe never blocks it.
_CHILD_LOG: Final = "harness-child.log"
#: All the child inherits: what the system needs, never a switch or a path of the developer's
#: ``.env`` (``just`` loads it into the parent).
_SYSTEM_VARIABLES: Final = (
    "APPDATA",
    "COMSPEC",
    "HOME",
    "LANG",
    "LC_ALL",
    "LD_LIBRARY_PATH",
    "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
)
_READY_TIMEOUT_S: Final = 60.0
#: Longer than the server's own graceful shutdown (30 s), so a kill here means it hung.
_STOP_TIMEOUT_S: Final = 60.0
_COMMAND_TIMEOUT_S: Final = 120.0
_TURN_TIMEOUT_S: Final = 180.0
_POLL_S: Final = 0.05
#: Longer than the job interval the child runs with (1 s): a tick has had its turn.
_SETTLED_FOR_S: Final = 1.5
_LOG_TAIL_LINES: Final = 40
_WAITING: Final = (
    (
        "recall units without a vector",
        "SELECT count(*) FROM recall_units WHERE embedding_model IS NULL",
    ),
    (
        "closed sessions without an episode",
        "SELECT count(*) FROM conversation_records "
        "WHERE closed_at IS NOT NULL AND episode_status = 'pending'",
    ),
)


@dataclass(frozen=True)
class Senses:
    """What the replaced senses report for the next turn."""

    text: str
    faces: tuple[str, ...]  # actor ids in view; () is nobody
    voice: str | None  # the actor speaking; None is an unknown voice


@dataclass(frozen=True)
class TurnResult:
    """One turn as the robot saw and heard it."""

    status_code: int
    response: str
    spoken: tuple[str, ...]  # every text the synthesizer received: the audible output
    latency_ms: float


@dataclass(frozen=True)
class HarnessPerson:
    """One invented person, set up by the real alta functions."""

    actor_id: str
    name: str
    role: Literal["owner", "guest"]


def _tone() -> bytes:
    """A 4 s, 220 Hz tone: WAV · 16000 Hz · mono · int16, long and loud enough to verify."""
    samples = array(
        "h",
        (round(8000 * math.sin(2 * math.pi * 220 * i / SAMPLE_RATE)) for i in range(64_000)),
    )
    if sys.byteorder == "big":
        samples.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())
    return buffer.getvalue()


def _frame() -> bytes:
    """A plain 64x64 PNG: a frame the image contract accepts; the faces come from ``Senses``."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    rows = (b"\x00" + b"\x80" * 64 * 3) * 64
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


_TONE: Final = _tone()
_FRAME: Final = _frame()


def _child_environment() -> dict[str, str]:
    environment = {name: os.environ[name] for name in _SYSTEM_VARIABLES if name in os.environ}
    # `PYTHONPATH` for `scripts`; offline, so a model library never asks the internet.
    return environment | {"PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1", "HF_HUB_OFFLINE": "1"}


async def spawn_child(
    folder: Path,
    mode: str,
    *args: str,
    stdin: int = subprocess.DEVNULL,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
) -> asyncio.subprocess.Process:
    """Start ``scripts.harness_server`` in *folder*, in its own process group on Windows.

    Args:
        folder: The harness folder: the child's working directory, where no ``.env`` lives.
        mode: ``prepare``, ``serve`` or ``admin``.
        args: The child's other arguments.
        stdin: As for ``asyncio.create_subprocess_exec``; so are *stdout* and *stderr*.

    Returns:
        The running process. The caller owns it and must see it end.
    """
    flags = 0
    if sys.platform == "win32":
        # So that CTRL_BREAK_EVENT reaches the child and nothing else.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "scripts.harness_server",
        mode,
        "--folder",
        str(folder),
        *args,
        cwd=folder,
        env=_child_environment(),
        creationflags=flags,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )


def _free_port() -> int:
    """A free loopback port, never the real server's."""
    while True:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        if port != _REAL_PORT:
            return port


def _waiting(database: Path) -> list[str]:
    """What the background jobs still owe, read without writing."""
    with contextlib.closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as conn:
        counts = ((name, int(conn.execute(query).fetchone()[0])) for name, query in _WAITING)
        return [f"{name} ({count})" for name, count in counts if count]


def _reply(response: httpx.Response, *, stream: bool) -> tuple[int, str]:
    """The status and the words of one answer; a stream that does not end in ``done`` is a 500."""
    if response.status_code != HTTPStatus.OK:
        return response.status_code, ""
    if not stream:
        return 200, str(response.json()["llm_response"])
    events = [json.loads(line) for line in response.text.splitlines() if line]
    if not events or events[-1]["type"] != "done":
        return 500, ""
    return 200, " ".join(e["text"] for e in events if e["type"] == "audio" and e["text"])


class HarnessServer:
    """One server over one folder: its database, documents, logs and port.

    Attributes:
        now: When the next child believes it is; ``None`` is the real time. It takes effect at
            the next ``prepare``, ``start`` or ``admin``.
    """

    def __init__(self, folder: Path, *, ollama_url: str, now: datetime | None = None) -> None:
        """Choose the folder and a port.

        Args:
            folder: An existing folder that belongs to this server alone.
            ollama_url: Where the child finds its language model.
            now: The child's clock at its start (it ticks on from there).
        """
        self._folder = folder.resolve()
        self._ollama_url = ollama_url
        self._port = _free_port()
        self._child: asyncio.subprocess.Process | None = None
        self.now = now

    @property
    def url(self) -> str:
        """The base URL of the server."""
        return f"http://127.0.0.1:{self._port}"

    async def prepare(self, people: Sequence[HarnessPerson], *, pin: str) -> None:
        """Set up the people, their consents and their enrolments in a new database.

        Args:
            people: Invented people, exactly one of them the owner.
            pin: The owner's PIN, invented too.

        Raises:
            RuntimeError: If the child could not do it.
        """
        payload = {"people": [asdict(person) for person in people], "pin": pin}
        code, _ = await self._command("prepare", payload)
        if code != 0:
            raise RuntimeError(f"prepare failed (exit {code})\n{self._log_tail()}")

    async def start(self) -> None:
        """Start the server and return when ``/ready`` answers 200.

        Raises:
            RuntimeError: If it is already running, exits, or is not ready in 60 s; no child is
                left behind.
        """
        if self._child is not None:
            raise RuntimeError("the server is already running")
        with (self._folder / _CHILD_LOG).open("ab") as log:
            self._child = await spawn_child(
                self._folder, "serve", *self._arguments(), stdout=log, stderr=log
            )
        try:
            await self._ready(self._child)
        except BaseException:
            await self.kill()
            raise

    async def turn(self, senses: Senses, *, stream: bool = False) -> TurnResult:
        """Post one utterance as the robot does, and wait until the server is done with it.

        Done includes what runs after the answer (the record, its vector), so the next turn's
        ``senses.json`` cannot reach this turn's voice check.

        Args:
            senses: What is heard and seen.
            stream: Use ``POST /transcribe/stream`` instead of ``POST /transcribe``.

        Returns:
            The turn's status, words, synthesized texts and latency to the last byte.

        Raises:
            httpx.HTTPError: If the server cannot be reached or drops the connection.
            RuntimeError: If the server ends without having finished the request.
        """
        (self._folder / SENSES_FILE).write_text(json.dumps(asdict(senses)), encoding="utf-8")
        heard_before = len(self._spoken())
        request_id = str(uuid4())
        files = {
            "audio": ("turn.wav", _TONE, "audio/wav"),
            "frame": ("frame.png", _FRAME, "image/png"),
        }
        started = time.perf_counter()
        async with httpx.AsyncClient(timeout=_TURN_TIMEOUT_S, trust_env=False) as client:
            response = await client.post(
                f"{self.url}/transcribe{'/stream' if stream else ''}",
                files=files,
                headers={"X-Request-ID": request_id},
            )
        latency_ms = (time.perf_counter() - started) * 1000
        await self._request_finished(request_id)
        status, words = _reply(response, stream=stream)
        return TurnResult(status, words, tuple(self._spoken()[heard_before:]), latency_ms)

    def interrupt(self) -> None:
        """Ask the server to stop, without waiting: CTRL_BREAK on Windows, SIGINT elsewhere."""
        if self._child is None or self._child.returncode is not None:
            return
        if sys.platform == "win32":
            self._child.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            self._child.send_signal(signal.SIGINT)

    async def stop(self) -> int:
        """Ask the server to stop and wait for it.

        Returns:
            Its exit code.

        Raises:
            RuntimeError: If it is not running, or had to be killed after 60 s.
        """
        child = self._child
        if child is None:
            raise RuntimeError("the server is not running")
        self.interrupt()
        try:
            code = await asyncio.wait_for(child.wait(), _STOP_TIMEOUT_S)
        except TimeoutError as exc:
            await self.kill()
            raise RuntimeError(f"the server did not stop\n{self._log_tail()}") from exc
        self._child = None
        return code

    async def kill(self) -> None:
        """End the child at once, if there is one: the way out of a failure."""
        child, self._child = self._child, None
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()

    async def settle(self, timeout_s: float = 120.0) -> None:
        """Wait until no unit waits for a vector and no closed session waits for its episode.

        One empty read is not enough: the job closes an idle session at its next tick, so
        the database must stay empty of both for longer than a tick.

        Args:
            timeout_s: Longest wait.

        Raises:
            TimeoutError: Naming what still waits, and how many.
        """
        deadline = time.monotonic() + timeout_s
        quiet_since: float | None = None
        while True:
            waiting = await asyncio.to_thread(_waiting, self._folder / DATABASE_NAME)
            now = time.monotonic()
            if waiting:
                quiet_since = None
                if now >= deadline:
                    raise TimeoutError(f"still waiting after {timeout_s:g} s: {', '.join(waiting)}")
            else:
                quiet_since = now if quiet_since is None else quiet_since
                if now - quiet_since >= _SETTLED_FOR_S:
                    return
            await asyncio.sleep(_POLL_S)

    async def admin(self, *argv: str, answers: Sequence[str]) -> tuple[int, list[str]]:
        """Run ``iroko-admin`` over the folder's database, with the server stopped.

        Args:
            argv: The command's arguments, as typed after ``iroko-admin``.
            answers: What would be typed at its prompts (values, the PIN, ``SI``), in order.

        Returns:
            The exit code and the lines it printed.

        Raises:
            RuntimeError: If the server is running.
        """
        if self._child is not None:
            raise RuntimeError("iroko-admin runs with the server stopped")
        return await self._command("admin", {"answers": list(answers)}, "--", *argv)

    def _arguments(self) -> list[str]:
        arguments = ["--ollama-url", self._ollama_url, "--port", str(self._port)]
        if self.now is not None:
            arguments += ["--now", self.now.isoformat()]
        return arguments

    async def _command(
        self, mode: str, payload: Mapping[str, object], *args: str
    ) -> tuple[int, list[str]]:
        """Run one short child to its end, its input on stdin and its lines on stdout."""
        with (self._folder / _CHILD_LOG).open("ab") as log:
            child = await spawn_child(
                self._folder,
                mode,
                *self._arguments(),
                *args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
            )
        try:
            output, _ = await asyncio.wait_for(
                child.communicate(json.dumps(payload).encode()), _COMMAND_TIMEOUT_S
            )
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        return await child.wait(), output.decode("utf-8", errors="replace").splitlines()

    async def _ready(self, child: asyncio.subprocess.Process) -> None:
        deadline = time.monotonic() + _READY_TIMEOUT_S
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if child.returncode is not None:
                    raise RuntimeError(
                        f"the server exited ({child.returncode})\n{self._log_tail()}"
                    )
                with contextlib.suppress(httpx.TransportError):
                    if (await client.get(f"{self.url}/ready")).status_code == HTTPStatus.OK:
                        return
                await asyncio.sleep(_POLL_S)
        raise RuntimeError(f"the server was not ready in time\n{self._log_tail()}")

    async def _request_finished(self, request_id: str) -> None:
        """Wait for the server's own "request ended" line, written after its background work."""
        deadline = time.monotonic() + _TURN_TIMEOUT_S
        while time.monotonic() < deadline:
            alive = self._child is not None and self._child.returncode is None
            if self._logged_end(request_id):
                return
            if not alive:
                break
            await asyncio.sleep(_POLL_S)
        raise RuntimeError(f"the server never finished the request\n{self._log_tail()}")

    def _logged_end(self, request_id: str) -> bool:
        for path in (self._folder / "logs").glob("*.log"):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if request_id in line and '"event": "http.request"' in line:
                    return True
        return False

    def _spoken(self) -> list[str]:
        path = self._folder / SPOKEN_FILE
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def _log_tail(self) -> str:
        path = self._folder / _CHILD_LOG
        if not path.is_file():
            return "(the child wrote no log)"
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-_LOG_TAIL_LINES:])
