"""What the memory benchmark relies on in the process harness (Plan 0097 D-8, D-9).

The clock the child starts at, both voice routes, the replaced senses, ``settle`` across a
restart and ``iroko-admin`` with typed answers. Invented people only.
"""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3

import pytest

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
            server.now = _DAY_ONE + timedelta(days=1)
            await server.start()
            await server.settle()
            written = rows(tmp_path, "SELECT created_at FROM conversation_episodes")
            assert await server.stop() == 0
        finally:
            await server.kill()
        refused, _ = await server.admin("export", "all", answers=["000000", "SI"])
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
        )
        server = HarnessServer(tmp_path, ollama_url="http://127.0.0.1:9")
        settling = asyncio.create_task(server.settle(timeout_s=3.0))
        await asyncio.sleep(0.4)  # the job closes an idle session at its next tick
        conn.execute("INSERT INTO conversation_records VALUES ('closed', 'pending')")
        conn.commit()
        with pytest.raises(TimeoutError, match=r"closed sessions without an episode \(1\)"):
            await settling
