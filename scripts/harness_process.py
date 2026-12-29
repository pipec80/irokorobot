"""The real server in a child process, driven from outside (Plan 0097 D-8).

The parent side: it prepares the people, starts and stops the child, posts turns as the robot
does and reads the database beside it. The child (``scripts/harness_server.py``) is the product's
own start with only the senses replaced; ``scripts/harness_protocol.py`` lists everything it
changes. Turns are sequential: one ``senses.json`` at a time.

Audio contract of the WAV posted: WAV · 16000 Hz · mono · int16.
"""

from __future__ import annotations

from array import array
import asyncio
import contextlib
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
import io
import json
import math
import os
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, Final
from uuid import uuid4
import wave
import zlib

import httpx

from scripts.harness_protocol import (
    COMPRESSED_CADENCES,
    CTRL_C_FILE,
    DATABASE_NAME,
    MODEL_SETTINGS,
    REPO_ROOT,
    SAMPLE_RATE,
    SENSES_FILE,
    SPOKEN_FILE,
    UNUSED_ANSWERS_EXIT,
    BackupPaths,
    HarnessPerson,
    Senses,
    backup_refusal,
    folder_refusal,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

__all__ = [
    "REPO_ROOT",
    "HarnessPerson",
    "HarnessServer",
    "RequestLog",
    "Senses",
    "TurnResult",
    "child_environment",
    "read_reply",
    "spawn_child",
]

#: The real server's port: the harness never takes it.
_REAL_PORT: Final = 8000
#: The child's console: both streams, in a file, so a full pipe never blocks it.
_CHILD_LOG: Final = "harness-child.log"
#: The product's deletion register, beside its database (``iroko-admin`` replays it).
_REGISTER_FILE: Final = "deletions.jsonl"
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
_CTRL_C_TIMEOUT_S: Final = 10.0
#: How long the system may take to say that a child has ended.
_DEATH_WAIT_S: Final = 1.0
_TURN_TIMEOUT_S: Final = 180.0
_POLL_S: Final = 0.05
#: Past the job interval: a tick has had its turn.
_TICK_MARGIN_S: Final = 0.5
_LOG_TAIL_LINES: Final = 40
#: While a session is open the background job does nothing but watch for it to go idle
#: (``has_open_record``), so nothing is owed yet. An idle one is closed at the next tick, which
#: the quiet window of ``settle`` covers.
_OPEN_SESSION: Final = "SELECT 1 FROM conversation_records WHERE closed_at IS NULL LIMIT 1"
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
    (
        "pending topics without a name",
        "SELECT count(*) FROM pending_topics WHERE state = 'unnamed'",
    ),
    (
        "document sections without a vector",
        "SELECT count(*) FROM document_sections "
        "WHERE embedding_model IS NULL AND vector_refused_by IS NULL",
    ),
)
#: Where each export of a running server's data goes: a new one each time, for the command
#: refuses a folder that holds anything.
_EXPORT_FOLDER: Final = "owner-export-"


@dataclass(frozen=True)
class TurnResult:
    """One turn as the robot saw and heard it."""

    status_code: int
    response: str
    spoken: tuple[str, ...]  # every text the synthesizer received: the audible output
    latency_ms: float
    completed: bool = True  # False: a stream that did not end in ``done``
    request_id: str = ""  # its ``X-Request-ID``, which the server's log lines carry


class TurnHungError(TimeoutError):
    """A live server did not finish a turn in the harness's time: silence or a stuck job."""

    def __init__(self, reason: str, spoken: tuple[str, ...]) -> None:
        """Keep what had been heard.

        Args:
            reason: What did not happen.
            spoken: Every text the synthesizer had received for the turn.
        """
        super().__init__(reason)
        self.spoken = spoken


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


def child_environment() -> dict[str, str]:
    """What the child inherits: the system's variables and nothing of the developer's."""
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
        env=child_environment(),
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
        if conn.execute(_OPEN_SESSION).fetchone() is not None:
            return []
        counts = ((name, int(conn.execute(query).fetchone()[0])) for name, query in _WAITING)
        return [f"{name} ({count})" for name, count in counts if count]


def _copy_database(database: Path, folder: Path) -> Path:
    """A consistent copy of a live database in *folder*, its deletion register beside it."""
    folder.mkdir()
    copy = folder / database.name
    with (
        contextlib.closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source,
        contextlib.closing(sqlite3.connect(copy)) as target,
    ):
        source.backup(target)
    if (register := database.with_name(_REGISTER_FILE)).is_file():
        shutil.copy(register, folder / _REGISTER_FILE)
    return copy


def read_reply(response: httpx.Response, *, stream: bool) -> tuple[int, str, bool]:
    """The status, the words and whether the answer was completed.

    Args:
        response: The whole answer to one turn.
        stream: Whether it came from ``POST /transcribe/stream``.

    Returns:
        A stream that ends without ``done`` (an ``error`` event or a cut) keeps its real status,
        with what was said so far and ``False``: a provider failure, not a wrong answer.
    """
    if response.status_code != HTTPStatus.OK:
        return response.status_code, "", False
    if not stream:
        return response.status_code, str(response.json()["llm_response"]), True
    events = [json.loads(line) for line in response.text.splitlines() if line]
    words = " ".join(e["text"] for e in events if e["type"] == "audio" and e["text"])
    return response.status_code, words, bool(events) and events[-1]["type"] == "done"


class RequestLog:
    """The child's JSON log, read once: which requests it has finished."""

    def __init__(self, folder: Path) -> None:
        """Read the ``*.log`` files of *folder* as they grow."""
        self._folder = folder
        # By file identity, not name: the midnight rotation renames the file.
        self._offsets: dict[int, int] = {}
        self._ended: set[str] = set()

    def has_ended(self, request_id: str) -> bool:
        """Whether the server wrote that this request ended, background work included."""
        if request_id not in self._ended:
            self._read_new_lines()
        return request_id in self._ended

    def _read_new_lines(self) -> None:
        for path in self._folder.glob("*.log"):
            with path.open("rb") as log:
                identity = os.fstat(log.fileno()).st_ino
                offset = self._offsets.get(identity, 0)
                log.seek(offset)
                data = log.read()
            complete = data.rfind(b"\n") + 1  # a half-written line waits for the next read
            self._offsets[identity] = offset + complete
            for line in data[:complete].splitlines():
                if b'"event": "http.request"' in line:
                    self._ended.add(str(json.loads(line)["request_id"]))


class HarnessServer:
    """One server over one folder: its database, documents, logs and port.

    With a clock (``now``), each child starts where the clock of the first one has got to, plus
    what :meth:`advance` added: it never goes back.
    """

    def __init__(
        self,
        folder: Path,
        *,
        ollama_url: str,
        now: datetime | None = None,
        product_cadences: bool = False,
        models: Mapping[str, str] | None = None,
        backup: BackupPaths | None = None,
    ) -> None:
        """Choose the folder.

        Args:
            folder: An existing folder that belongs to this server alone.
            ollama_url: Where the child finds its language model.
            now: The first child's clock at its start (it ticks on from there); ``None`` is the
                real time.
            product_cadences: Run the background work at the product's pace instead of
                ``COMPRESSED_CADENCES``; ``settle`` then needs a longer timeout.
            models: Model names for the child, keyed by ``MODEL_SETTINGS``; the product's
                defaults otherwise.
            backup: Where ``iroko-admin backup`` and ``restore`` work, beside *folder*; without
                it the child has no backup configured.

        Raises:
            ValueError: If the folder is one the harness may not touch, the backup is not beside
                it, or *models* names something that is not a model setting.
        """
        self._folder = folder.resolve()
        if reason := folder_refusal(self._folder, self._folder / DATABASE_NAME):
            raise ValueError(f"harness folder refused: {reason}")
        if unknown := set(models or {}) - set(MODEL_SETTINGS):
            raise ValueError(f"not a model setting: {sorted(unknown)}")
        if backup is not None and (reason := backup_refusal(self._folder, backup)):
            raise ValueError(f"harness backup refused: {reason}")
        self._backup = backup
        self._models = dict(models or {})
        self._exports = 0
        self._ollama_url = ollama_url
        self._product_cadences = product_cadences
        self._clock = now
        self._advanced = timedelta()
        self._first_child_at: float | None = None
        self._port: int | None = None
        self._child: asyncio.subprocess.Process | None = None
        self._log = RequestLog(self._folder / "logs")

    @property
    def url(self) -> str:
        """The base URL of the server, from its latest start on."""
        if self._port is None:
            raise RuntimeError("the server has not started")
        return f"http://127.0.0.1:{self._port}"

    @property
    def folder(self) -> Path:
        """The folder that holds this server's database, documents and logs."""
        return self._folder

    @property
    def pid(self) -> int | None:
        """The process id of the server's current child, if there is one."""
        return None if self._child is None else self._child.pid

    @property
    def running(self) -> bool:
        """Whether the server's process is alive."""
        return self._child is not None and self._child.returncode is None

    @property
    def exited(self) -> bool:
        """Whether the child ended by itself: nobody asked it to stop or killed it."""
        return self._child is not None and self._child.returncode is not None

    @property
    def can_back_up(self) -> bool:
        """Whether the child was given somewhere to back up."""
        return self._backup is not None

    async def died(self) -> bool:
        """:attr:`exited`, after giving the system a moment to say so."""
        if self._child is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._child.wait(), _DEATH_WAIT_S)
        return self.exited

    def advance(self, by: timedelta) -> None:
        """Move the clock forward, from the next ``prepare``, ``start`` or ``admin`` on.

        Args:
            by: Zero or more.

        Raises:
            ValueError: If *by* would take the clock back.
            RuntimeError: If the server was built without ``now``.
        """
        if by < timedelta():
            raise ValueError("the clock never goes back")
        if self._clock is None:
            raise RuntimeError("advance needs a clock: pass now=")
        self._advanced += by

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

    async def enrol(self, people: Sequence[HarnessPerson]) -> None:
        """Enrol these people's faces and voices again, with the server stopped.

        A restored backup holds no biometrics (Plan 0097 D-2): the real enrolment functions are
        run over the people it does hold.

        Args:
            people: As given to :meth:`prepare`.

        Raises:
            RuntimeError: If the server is running or the child could not do it.
        """
        if self._child is not None:
            raise RuntimeError("enrolment runs with the server stopped")
        code, _ = await self._command("enrol", {"people": [asdict(person) for person in people]})
        if code != 0:
            raise RuntimeError(f"enrolment failed (exit {code})\n{self._log_tail()}")

    async def start(self) -> None:
        """Start the server and return when ``/ready`` answers 200.

        Raises:
            RuntimeError: If it is already running, exits, or is not ready in 60 s; no child is
                left behind.
        """
        if self._child is not None:
            raise RuntimeError("the server is already running")
        self._port = _free_port()
        with (self._folder / _CHILD_LOG).open("ab") as log:
            self._child = await spawn_child(
                self._folder, "serve", *self._arguments(self._port), stdout=log, stderr=log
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
            TurnHungError: If a live server does not answer, or finish, in time.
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
        try:
            async with httpx.AsyncClient(timeout=_TURN_TIMEOUT_S, trust_env=False) as client:
                response = await client.post(
                    f"{self.url}/transcribe{'/stream' if stream else ''}",
                    files=files,
                    headers={"X-Request-ID": request_id},
                )
            latency_ms = (time.perf_counter() - started) * 1000
            await self._request_finished(request_id)
        except (httpx.ReadTimeout, httpx.WriteTimeout, TimeoutError) as exc:
            heard = tuple(self._spoken()[heard_before:])
            raise TurnHungError("the server did not finish the turn", heard) from exc
        status, words, completed = read_reply(response, stream=stream)
        spoken = tuple(self._spoken()[heard_before:])
        return TurnResult(status, words, spoken, latency_ms, completed, request_id)

    def interrupt(self) -> None:
        """Ask the server to stop, without waiting: CTRL_BREAK on Windows, SIGINT elsewhere."""
        if self._child is None or self._child.returncode is not None:
            return
        if sys.platform == "win32":
            self._child.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            self._child.send_signal(signal.SIGINT)

    async def ctrl_c(self) -> None:
        """Press Ctrl+C once: a real SIGINT in the server's main thread. Does not wait for it.

        Windows cannot send Ctrl+C to one process group, so there the child raises it itself
        when ``CTRL_C_FILE`` appears. It removes the file to take the request and raises the
        signal at once: this returns when the request is taken.

        Raises:
            RuntimeError: If the server is not running, or never took the request.
        """
        child = self._child
        if child is None or child.returncode is not None:
            raise RuntimeError("the server is not running")
        if sys.platform != "win32":
            child.send_signal(signal.SIGINT)
            return
        request = self._folder / CTRL_C_FILE
        request.touch()
        deadline = time.monotonic() + _CTRL_C_TIMEOUT_S
        while request.exists():
            if time.monotonic() >= deadline or child.returncode is not None:
                raise RuntimeError(f"the server never took the Ctrl+C\n{self._log_tail()}")
            await asyncio.sleep(_POLL_S)

    async def wait(self) -> int:
        """Wait for the server to end.

        Returns:
            Its exit code.

        Raises:
            RuntimeError: If it is not running, or had to be killed after 60 s.
        """
        child = self._child
        if child is None:
            raise RuntimeError("the server is not running")
        try:
            code = await asyncio.wait_for(child.wait(), _STOP_TIMEOUT_S)
        except TimeoutError as exc:
            await self.kill()
            raise RuntimeError(f"the server did not stop\n{self._log_tail()}") from exc
        self._child = None
        return code

    async def stop(self) -> int:
        """Ask the server to stop (see :meth:`interrupt`) and wait for it.

        Returns:
            Its exit code.

        Raises:
            RuntimeError: If it is not running, or had to be killed after 60 s.
        """
        self.interrupt()
        return await self.wait()

    async def kill(self) -> None:
        """End the child at once, if there is one: the way out of a failure."""
        child, self._child = self._child, None
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()

    async def settle(self, timeout_s: float = 120.0) -> None:
        """Wait until the background job owes nothing.

        That is: no unit or document section without a vector, no closed session without its
        episode and no pending topic without a name. While a session is open the job does none
        of it, so nothing is waited for. What runs after an answer (the record, the candidate
        the next turn may offer) is already waited for by :meth:`turn`.

        One empty read is not enough: the job closes an idle session at its next tick, so
        the database must stay empty of both for longer than a tick.

        Args:
            timeout_s: Longest wait.

        Raises:
            TimeoutError: Naming what still waits, and how many.
        """
        job = COMPRESSED_CADENCES[0]
        interval = job.product if self._product_cadences else job.used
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
                if now - quiet_since >= interval + _TICK_MARGIN_S:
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
            RuntimeError: If the server is running, or an answer was never asked for: the
                script and the command no longer agree.
        """
        if self._child is not None:
            raise RuntimeError("iroko-admin runs with the server stopped")
        code, lines = await self._command("admin", {"answers": list(answers)}, "--", *argv)
        if code == UNUSED_ANSWERS_EXIT:
            raise RuntimeError(f"iroko-admin left answers unused\n{self._log_tail()}")
        return code, lines

    async def export_copy(self, *, pin: str) -> Path:
        """``iroko-admin export all`` over a copy of the database, also while the server runs.

        The owner's own export without stopping the server in the middle of a scenario, which
        would drop what it holds in memory.

        Args:
            pin: The owner's PIN.

        Returns:
            The ``exportacion.json`` the command wrote, under a new folder.

        Raises:
            RuntimeError: If the command did not write it.
        """
        self._exports += 1
        folder = self._folder / f"{_EXPORT_FOLDER}{self._exports}"
        copy = await asyncio.to_thread(_copy_database, self._folder / DATABASE_NAME, folder)
        database = copy.relative_to(self._folder).as_posix()
        code, _ = await self._command(
            "admin", {"answers": [pin, "SI"]}, "--database", database, "--", "export", "all"
        )
        written = list(folder.glob("exports/*/exportacion.json"))
        if code != 0 or len(written) != 1:
            raise RuntimeError(f"the export failed (exit {code})\n{self._log_tail()}")
        return written[0]

    def _arguments(self, port: int) -> list[str]:
        arguments = ["--ollama-url", self._ollama_url, "--port", str(port)]
        arguments += [f"--model={name}={value}" for name, value in self._models.items()]
        if self._backup is not None:
            arguments += [
                f"--restic={self._backup.restic}",
                f"--backup-repository={self._backup.repository}",
                f"--backup-password-file={self._backup.password_file}",
            ]
        if self._product_cadences:
            arguments.append("--product-cadences")
        if instant := self._instant():
            arguments += ["--now", instant.isoformat()]
        return arguments

    def _instant(self) -> datetime | None:
        """The clock a child starting now is given.

        A child starts it after this was read, so it is never ahead: the next one, given what has
        passed since, never starts before any instant an earlier child saw.
        """
        if self._clock is None:
            return None
        if self._first_child_at is None:
            self._first_child_at = time.monotonic()
        passed = timedelta(seconds=time.monotonic() - self._first_child_at)
        return self._clock + passed + self._advanced

    async def _command(
        self, mode: str, payload: Mapping[str, object], *args: str
    ) -> tuple[int, list[str]]:
        """Run one short child to its end, its input on stdin and its lines on stdout."""
        with (self._folder / _CHILD_LOG).open("ab") as log:
            child = await spawn_child(
                self._folder,
                mode,
                *self._arguments(_free_port()),  # nothing listens there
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
        while True:
            alive = self.running  # read first: it may write the line and then end
            if self._log.has_ended(request_id):
                return
            if not alive:
                raise RuntimeError(f"the server never finished the request\n{self._log_tail()}")
            if time.monotonic() >= deadline:
                raise TimeoutError("the server never finished the request")
            await asyncio.sleep(_POLL_S)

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
