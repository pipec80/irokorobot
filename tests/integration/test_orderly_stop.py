"""The real server, in a child process, stops in order (Plan 0097 D-8, Review Focus 4).

The child is the product's own start (``server.main.main``) with only the senses replaced; see
``scripts/harness_server.py``. Its database, documents and logs live in ``tmp_path`` and the
people are invented.
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from pathlib import Path
import sqlite3
import time

import httpx
import pytest
import sqlite_vec

from scripts.harness_process import HarnessPerson, HarnessServer, Senses, spawn_child
from tests.support.fake_ollama import FakeOllama

pytestmark = [pytest.mark.integration, pytest.mark.process]

_OWNER = HarnessPerson(actor_id="owner", name="Tarsila Ficticia", role="owner")
_PIN = "246810"
_REFUSED_WITHIN_S = 20.0

_servers: list[HarnessServer] = []


@pytest.fixture(autouse=True)
async def _no_child_survives_the_test() -> AsyncIterator[None]:
    """Kill, by its own handle, every server a failing test left running."""
    yield
    while _servers:
        await _servers.pop().kill()


async def started(folder: Path, ollama: FakeOllama) -> HarnessServer:
    """Prepare one owner and start the server."""
    server = HarnessServer(folder, ollama_url=ollama.url)
    _servers.append(server)
    await server.prepare([_OWNER], pin=_PIN)
    await server.start()
    return server


def owner_says(text: str) -> Senses:
    """The owner alone in view, speaking."""
    return Senses(text=text, faces=(_OWNER.actor_id,), voice=_OWNER.actor_id)


def stored_turns(folder: Path) -> int:
    """How many utterances the record holds: a row carries what was heard and what was said.

    Read ``immutable``, after the stop: it must neither checkpoint nor leave a write-ahead log.
    """
    uri = f"{(folder / 'omnibot.db').as_uri()}?mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute(
            "SELECT coalesce(sum((heard != '') + (said != '')), 0) FROM conversation_turns"
        ).fetchone()
    return int(row[0])


def integrity(folder: Path) -> str:
    """SQLite's own verdict on the database the server left behind."""
    with contextlib.closing(sqlite3.connect(folder / "omnibot.db")) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0])


async def refused(url: str) -> None:
    """Wait until the server takes no new connection: its stop has begun."""
    target = httpx.URL(url)
    deadline = time.monotonic() + _REFUSED_WITHIN_S
    while time.monotonic() < deadline:
        try:
            _, writer = await asyncio.open_connection(target.host, target.port)
        except OSError:
            return
        writer.close()
        await asyncio.sleep(0.1)
    raise AssertionError("the server still takes new connections")


def shut_down_in_order(folder: Path) -> bool:
    """Whether uvicorn ran the lifespan shutdown: a forced exit skips it."""
    log = (folder / "logs" / "server.log").read_text(encoding="utf-8")
    return "Waiting for application shutdown." in log


async def test_a_stop_lets_the_turn_in_flight_finish(tmp_path: Path) -> None:
    async with FakeOllama(reply="Claro que sí.", delay_s=3.0) as ollama:
        server = await started(tmp_path, ollama)
        turn = asyncio.create_task(server.turn(owner_says("Cuéntame algo del mar canario.")))
        await ollama.first_request()
        code = await server.stop()
    assert (await turn).status_code == 200
    assert code == 0
    assert stored_turns(tmp_path) == 2  # the question and its answer
    assert not (tmp_path / "omnibot.db-wal").exists()


async def test_a_new_turn_is_refused_once_the_stop_began(tmp_path: Path) -> None:
    async with FakeOllama(reply="Claro que sí.", delay_s=6.0) as ollama:
        server = await started(tmp_path, ollama)
        in_flight = asyncio.create_task(server.turn(owner_says("Cuéntame algo del mar canario.")))
        await ollama.first_request()
        stopping = asyncio.create_task(server.stop())
        await refused(server.url)
        # A bare request: a second `turn()` would rewrite the senses the first one still reads.
        async with httpx.AsyncClient(trust_env=False) as client:
            with pytest.raises(httpx.ConnectError):
                await client.post(f"{server.url}/transcribe", files={"audio": ("turn.wav", b"")})
        assert await stopping == 0
    assert (await in_flight).status_code == 200
    assert stored_turns(tmp_path) == 2  # only the turn that was in flight


async def test_a_stop_does_not_wait_for_an_idle_connection(tmp_path: Path) -> None:
    async with FakeOllama(reply="Claro que sí.") as ollama:
        server = await started(tmp_path, ollama)
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(f"{server.url}/health")).status_code == 200
            began = time.monotonic()
            code = await server.stop()
            took = time.monotonic() - began
    assert code == 0
    assert took < 5.0


async def test_one_ctrl_c_lets_the_turn_in_flight_finish(tmp_path: Path) -> None:
    async with FakeOllama(reply="Claro que sí.", delay_s=6.0) as ollama:
        server = await started(tmp_path, ollama)
        turn = asyncio.create_task(server.turn(owner_says("Cuéntame algo del mar canario.")))
        await ollama.first_request()
        await server.ctrl_c()  # what the operator presses
        code = await server.wait()
    assert (await turn).status_code == 200
    assert code == 0
    assert shut_down_in_order(tmp_path)
    assert stored_turns(tmp_path) == 2
    assert not (tmp_path / "omnibot.db-wal").exists()


async def test_a_second_ctrl_c_forces_the_exit_and_leaves_a_sound_database(tmp_path: Path) -> None:
    async with FakeOllama(reply="Claro que sí.", delay_s=10.0) as ollama:
        server = await started(tmp_path, ollama)
        turn = asyncio.create_task(server.turn(owner_says("Cuéntame algo del mar canario.")))
        await ollama.first_request()
        await server.ctrl_c()
        await refused(server.url)
        assert server.running  # the second press finds it still waiting for the answer
        await server.ctrl_c()
        code = await server.wait()
        # Forced, but not sooner: uvicorn still awaits `Server.wait_closed`, which since Python
        # 3.12.1 waits for the open connection. What it skips is the lifespan shutdown.
        with contextlib.suppress(httpx.HTTPError, RuntimeError):
            await turn
    assert code == 0
    assert not shut_down_in_order(tmp_path)
    assert integrity(tmp_path) == "ok"


async def test_the_harness_refuses_a_database_outside_its_folder(tmp_path: Path) -> None:
    folder = tmp_path / "harness"
    folder.mkdir()
    outside = tmp_path / "outside.db"
    nowhere = ("--ollama-url", "http://127.0.0.1:9", "--port", "9")
    child = await spawn_child(folder, "serve", *nowhere, "--database", str(outside))
    try:
        code = await asyncio.wait_for(child.wait(), timeout=60)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert code == 2
    assert not outside.exists()
