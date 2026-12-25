"""What the memory benchmark relies on in the process harness (Plan 0097 D-8, D-9).

The clock the child starts at, both voice routes, the replaced senses, ``settle`` across a
restart and ``iroko-admin`` with typed answers. Invented people only.
"""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import httpx
import pytest

from scripts import harness_process
from scripts.harness_process import HarnessPerson, HarnessServer, Senses
from tests.support.fake_ollama import FakeOllama

pytestmark = [pytest.mark.integration, pytest.mark.process]

_OWNER = HarnessPerson(actor_id="owner", name="Tarsila Ficticia", role="owner")
_GUEST = HarnessPerson(actor_id="guest", name="Baltasar Ficticio", role="guest")
_PIN = "246810"
_DAY_ONE = datetime(2027, 3, 1, 15, 0, tzinfo=UTC)
_REPLY = "Claro que sí."


def rows(folder: Path, query: str) -> list[tuple[object, ...]]:
    """Read the harness database beside, or after, the server."""
    uri = f"{(folder / 'omnibot.db').as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        return conn.execute(query).fetchall()


async def test_the_harness_drives_a_restart_a_day_later_and_the_admin(tmp_path: Path) -> None:
    async with FakeOllama(reply=_REPLY) as ollama:
        server = HarnessServer(tmp_path, ollama_url=ollama.url, now=_DAY_ONE)
        await server.prepare([_OWNER, _GUEST], pin=_PIN)
        await server.start()
        try:
            with pytest.raises(RuntimeError, match="server stopped"):
                await server.admin("list", answers=[_PIN])
            mine = await server.turn(Senses("Hoy arreglé la radio canaria.", ("owner",), "owner"))
            unknown = await server.turn(
                Senses("Mañana pinto el faro canario.", ("owner",), None), stream=True
            )
            visit = await server.turn(Senses("Vengo de visita.", ("guest",), "guest"))
            assert await server.stop() == 0
            server.advance(timedelta(days=1))
            await server.start()
            await server.settle()
            written = rows(tmp_path, "SELECT created_at FROM conversation_episodes")
            assert await server.stop() == 0
        finally:
            await server.kill()
        with pytest.raises(RuntimeError, match="unused"):  # `list` asks for nothing
            await server.admin("list", answers=[_PIN])
        refused, _ = await server.admin("export", "all", answers=["000000"] * 3)
        code, lines = await server.admin("export", "all", answers=[_PIN, "SI"])

    for turn in (mine, unknown, visit):
        assert (turn.status_code, turn.response, turn.spoken) == (200, _REPLY, (_REPLY,))
        assert turn.latency_ms > 0
    heard = "SELECT verdict, heard FROM conversation_turns ORDER BY id LIMIT 2"
    (first, first_heard), (second, _) = rows(tmp_path, heard)
    assert (first, first_heard) == ("verified", "Hoy arreglé la radio canaria.")
    assert second != "verified"  # nobody recognised that voice
    assert [str(created)[:10] for (created,) in written] == ["2027-03-02"]
    assert refused == 1  # the typed PIN is the one that is checked
    assert code == 0, lines
    assert list((tmp_path / "exports").glob("*/exportacion.md"))  # and never outside


async def test_settle_waits_past_one_empty_read_and_names_what_waits(tmp_path: Path) -> None:
    with contextlib.closing(sqlite3.connect(tmp_path / "omnibot.db")) as conn:
        conn.executescript(
            "CREATE TABLE recall_units (embedding_model TEXT);"
            "CREATE TABLE conversation_records (closed_at TEXT, episode_status TEXT);"
            "CREATE TABLE pending_topics (state TEXT);"
            "CREATE TABLE document_sections (embedding_model TEXT, vector_refused_by TEXT);"
        )
        server = HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")
        settling = asyncio.create_task(server.settle(timeout_s=3.0))
        await asyncio.sleep(0.4)  # the job closes an idle session at its next tick
        conn.execute("INSERT INTO conversation_records VALUES ('closed', 'pending')")
        conn.commit()
        with pytest.raises(TimeoutError, match=r"closed sessions without an episode \(1\)"):
            await settling


def mine(text: str) -> Senses:
    """The owner alone in view, speaking."""
    return Senses(text, ("owner",), "owner")


def said_at(folder: Path) -> list[datetime]:
    """When each recorded exchange was said, by the child's clock."""
    query = "SELECT said_at FROM conversation_turns ORDER BY id"
    return [datetime.fromisoformat(str(value)) for (value,) in rows(folder, query)]


async def test_a_restart_does_not_rewind_the_clock(tmp_path: Path) -> None:
    async with FakeOllama(reply=_REPLY) as ollama:
        server = HarnessServer(tmp_path, ollama_url=ollama.url, now=_DAY_ONE)
        await server.prepare([_OWNER], pin=_PIN)
        try:
            await server.start()
            await asyncio.sleep(3)  # a child that has run for a while
            await server.turn(mine("La radio canaria suena."))
            await server.stop()
            await server.start()
            await server.turn(mine("El faro canario alumbra."))
            await server.stop()
        finally:
            await server.kill()
    first, second = said_at(tmp_path)
    assert first < second


async def test_advance_moves_the_clock_by_what_was_asked(tmp_path: Path) -> None:
    async with FakeOllama(reply=_REPLY) as ollama:
        server = HarnessServer(tmp_path, ollama_url=ollama.url, now=_DAY_ONE)
        await server.prepare([_OWNER], pin=_PIN)
        try:
            await server.start()
            await server.turn(mine("La radio canaria suena."))
            await server.stop()
            server.advance(timedelta(days=3))
            await server.start()
            await server.turn(mine("El faro canario alumbra."))
            await server.stop()
        finally:
            await server.kill()
    first, second = said_at(tmp_path)
    assert timedelta(days=3) < second - first < timedelta(days=3, minutes=1)
    with pytest.raises(ValueError, match="back"):
        server.advance(timedelta(seconds=-1))


async def test_the_products_cadences_can_be_asked_for(tmp_path: Path) -> None:
    async with FakeOllama(reply=_REPLY) as ollama:
        server = HarnessServer(tmp_path, ollama_url=ollama.url, now=_DAY_ONE, product_cadences=True)
        await server.prepare([_OWNER], pin=_PIN)
        try:
            await server.start()
            await server.turn(mine("La radio canaria suena."))
            await server.stop()
            server.advance(timedelta(hours=1))
            await server.start()
            # The session closes at start-up; the diary waits for the product's quiet period.
            with pytest.raises(TimeoutError, match="without an episode"):
                await server.settle(timeout_s=4.0)
        finally:
            await server.kill()


def test_a_stream_without_done_is_marked_incomplete() -> None:
    def answer(*events: dict[str, str]) -> httpx.Response:
        return httpx.Response(200, text="".join(f"{json.dumps(event)}\n" for event in events))

    said = {"type": "audio", "text": "Claro"}
    failed = answer(said, {"type": "error"})
    assert harness_process.read_reply(failed, stream=True) == (200, "Claro", False)
    ended = answer(said, {"type": "done"})
    assert harness_process.read_reply(ended, stream=True) == (200, "Claro", True)


def test_the_log_is_read_once_and_follows_a_rotation(tmp_path: Path) -> None:
    def line(request_id: str) -> str:
        return f'{{"event": "http.request", "request_id": "{request_id}"}}\n'

    live = tmp_path / "server.log"
    live.write_text(line("a") + line("b")[:20], encoding="utf-8", newline="\n")
    log = harness_process.RequestLog(tmp_path)
    assert log.has_ended("a")
    assert not log.has_ended("b")  # half a line is not a line
    # What was read is not read again: a rewritten first line goes unseen.
    live.write_text(line("z") + line("b"), encoding="utf-8", newline="\n")
    assert log.has_ended("b")
    assert not log.has_ended("z")
    live.rename(tmp_path / "server.2027-03-01.log")
    live.write_text(line("c"), encoding="utf-8", newline="\n")
    assert log.has_ended("c")


def test_the_port_is_chosen_at_start(tmp_path: Path) -> None:
    server = HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")
    with pytest.raises(RuntimeError, match="not started"):
        _ = server.url
