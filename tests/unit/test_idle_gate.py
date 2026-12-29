"""The idle gate: what is process-local about "nobody is talking to the robot" (Plan 0093 Task 3).

Every time is passed in, so no test reads the wall clock or sleeps.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
import httpx
import pytest
from server.idle_gate import (
    PROBE_PATHS,
    IdleGate,
    InFlightMiddleware,
    heard_nothing,
    idle_gate,
)
from server.settings import Settings, settings

from server import main

_QUIET = timedelta(seconds=120)
# A developer's `.env` may switch the face and speaker models on: no lifespan here loads them.
_LIFESPAN_SETTINGS = Settings(
    memory_enabled=False,
    face_authentication_enabled=False,
    speaker_authentication_enabled=False,
    conversation_record_enabled=False,
    recall_enabled=False,
    document_queue_enabled=False,
)
_T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _gate() -> IdleGate:
    return IdleGate(_QUIET)


# --- the gate itself ----------------------------------------------------------------------


@pytest.mark.unit
def test_a_gate_nobody_started_asks_nothing_of_the_clock() -> None:
    """Before the lifespan arms it (a test, a script) only a request in flight makes it busy."""
    assert _gate().is_idle(_T0)


@pytest.mark.unit
def test_after_start_up_the_gate_is_busy_for_exactly_the_quiet_period() -> None:
    gate = _gate()
    gate.started(_T0)

    assert not gate.is_idle(_T0)
    assert not gate.is_idle(_T0 + _QUIET - timedelta(seconds=1))
    assert gate.is_idle(_T0 + _QUIET)


@pytest.mark.unit
def test_a_request_in_flight_makes_the_gate_busy_however_long_ago_the_last_turn_was() -> None:
    gate = _gate()
    gate.started(_T0)
    later = _T0 + 10 * _QUIET

    gate.request_started()

    assert gate.busy.is_set()
    assert not gate.is_idle(later)


@pytest.mark.unit
def test_the_end_of_a_turn_starts_the_quiet_period_again() -> None:
    gate = _gate()
    gate.started(_T0)
    gate.request_started()
    ended = _T0 + 10 * _QUIET

    gate.request_finished()
    gate.turn_ended(ended)

    assert not gate.busy.is_set()
    assert not gate.is_idle(ended + _QUIET - timedelta(seconds=1))
    assert gate.is_idle(ended + _QUIET)


@pytest.mark.unit
def test_busy_stays_set_until_the_last_of_two_overlapping_requests_finishes() -> None:
    gate = _gate()

    gate.request_started()
    gate.request_started()
    gate.request_finished()
    assert gate.busy.is_set()
    assert not gate.is_idle(_T0)

    gate.request_finished()
    assert not gate.busy.is_set()
    assert gate.is_idle(_T0)


@pytest.mark.unit
def test_stopping_the_gate_forgets_start_up_and_ignores_a_late_turn() -> None:
    """The lifespan disarms the gate on shutdown; a turn finishing after that leaves no trace."""
    gate = _gate()
    gate.started(_T0)

    gate.stopped()
    gate.turn_ended(_T0 + _QUIET)

    assert gate.is_idle(_T0)


@pytest.mark.unit
def test_the_module_gate_takes_its_quiet_period_from_the_settings() -> None:
    gate = idle_gate
    gate.started(_T0)
    try:
        quiet = timedelta(seconds=settings.document_queue_quiet_s)
        assert not gate.is_idle(_T0 + quiet - timedelta(seconds=1))
        assert gate.is_idle(_T0 + quiet)
    finally:
        gate.stopped()


@pytest.mark.unit
def test_the_default_quiet_period_is_two_minutes() -> None:
    assert Settings.model_fields["document_queue_quiet_s"].default == 120


# --- the middleware -----------------------------------------------------------------------


def _clock() -> datetime:
    return _T0


def _app(gate: IdleGate, routes: Callable[[FastAPI], None]) -> FastAPI:
    app = FastAPI()
    app.add_middleware(InFlightMiddleware, gate=gate, clock=_clock)
    routes(app)
    return app


@pytest.mark.api
async def test_a_slow_handler_holds_the_gate_busy_until_its_response_is_sent() -> None:
    gate = _gate()
    gate.started(_T0 - 10 * _QUIET)
    release = asyncio.Event()
    entered = asyncio.Event()

    def routes(app: FastAPI) -> None:
        @app.get("/slow")
        async def slow() -> dict[str, bool]:
            entered.set()
            await release.wait()
            return {"ok": True}

    transport = httpx.ASGITransport(app=_app(gate, routes))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.get("/slow"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert gate.busy.is_set()
        assert not gate.is_idle(_T0 + 10 * _QUIET)

        release.set()
        response = await asyncio.wait_for(pending, timeout=5)

    assert response.status_code == 200
    assert not gate.busy.is_set()
    # The middleware's own turn_ended (clock: _T0) restarted the quiet period.
    assert not gate.is_idle(_T0 + _QUIET - timedelta(seconds=1))
    assert gate.is_idle(_T0 + _QUIET)


def _http_scope(path: str) -> dict[str, object]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "server": ("test", 80),
        "client": ("test", 1),
    }


@pytest.mark.api
async def test_a_streaming_body_keeps_the_gate_busy_until_its_last_chunk_is_sent() -> None:
    """The reason the middleware is pure ASGI: a voice turn streams its sentences (NDJSON)."""
    gate = _gate()
    first_chunk_sent = asyncio.Event()
    release = asyncio.Event()

    def routes(app: FastAPI) -> None:
        @app.get("/stream")
        async def stream() -> StreamingResponse:
            async def chunks() -> AsyncIterator[bytes]:
                yield b"first-chunk"
                await release.wait()
                yield b"last-chunk"

            return StreamingResponse(chunks())

    sent: list[bytes] = []

    async def receive() -> dict[str, object]:
        await asyncio.Event().wait()  # the client never hangs up
        raise AssertionError("unreachable")

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.body":
            sent.append(bytes(message.get("body", b"")))  # type: ignore[arg-type]  # test double
            if sent[0]:
                first_chunk_sent.set()

    app = _app(gate, routes)
    request = asyncio.create_task(app(_http_scope("/stream"), receive, send))  # type: ignore[arg-type]  # test double
    await asyncio.wait_for(first_chunk_sent.wait(), timeout=5)
    assert gate.busy.is_set()

    release.set()
    await asyncio.wait_for(request, timeout=5)

    assert b"last-chunk" in sent
    assert not gate.busy.is_set()


@pytest.mark.api
@pytest.mark.parametrize("path", sorted(PROBE_PATHS))
def test_the_liveness_and_readiness_probes_do_not_count(path: str) -> None:
    gate = Mock(wraps=_gate())

    def routes(app: FastAPI) -> None:
        @app.get("/health")
        def health() -> dict[str, str]:
            return {"status": "ok"}

        @app.get("/ready")
        def ready() -> dict[str, str]:
            return {"status": "ready"}

    with TestClient(_app(gate, routes)) as client:
        assert client.get(path).status_code == 200

    gate.request_started.assert_not_called()
    gate.turn_ended.assert_not_called()


@pytest.mark.api
def test_the_probe_paths_are_exactly_health_and_ready() -> None:
    assert frozenset({"/health", "/ready"}) == PROBE_PATHS


@pytest.mark.api
def test_the_count_returns_to_zero_after_a_handler_raises() -> None:
    gate = _gate()

    def routes(app: FastAPI) -> None:
        @app.get("/boom")
        def boom() -> None:
            raise RuntimeError("canary failure")

    with TestClient(_app(gate, routes), raise_server_exceptions=False) as client:
        assert client.get("/boom").status_code == 500

    assert not gate.busy.is_set()
    assert gate.is_idle(_T0)
    gate.request_started()
    gate.request_finished()
    assert not gate.busy.is_set()


@pytest.mark.api
def test_a_request_that_ends_in_an_error_still_starts_the_quiet_period() -> None:
    gate = _gate()
    gate.started(_T0 - 10 * _QUIET)

    def routes(app: FastAPI) -> None:
        @app.get("/boom")
        def boom() -> None:
            raise RuntimeError("canary failure")

    with TestClient(_app(gate, routes), raise_server_exceptions=False) as client:
        client.get("/boom")

    assert not gate.is_idle(_T0 + _QUIET - timedelta(seconds=1))
    assert gate.is_idle(_T0 + _QUIET)


@pytest.mark.api
@pytest.mark.parametrize("refused", [False, True], ids=["answered", "refused"])
def test_a_request_that_heard_nothing_leaves_the_quiet_period_where_it_was(refused: bool) -> None:
    """House noise is no turn (Plan 0095, F-16): a 422 of silence and a «no te entendí»."""
    gate = _gate()
    gate.started(_T0 - 10 * _QUIET)

    def routes(app: FastAPI) -> None:
        @app.get("/noise")
        def noise(request: Request) -> dict[str, bool]:
            heard_nothing(request.scope)
            if refused:
                raise HTTPException(status_code=422, detail="canary")
            return {"ok": True}

    with TestClient(_app(gate, routes)) as client:
        assert client.get("/noise").status_code == (422 if refused else 200)

    assert not gate.busy.is_set()
    assert gate.is_idle(_T0)


@pytest.mark.api
async def test_noise_beside_a_real_turn_does_not_hide_the_turn() -> None:
    """The mark belongs to one request, whichever of the two ends last."""
    gate = _gate()
    gate.started(_T0 - 10 * _QUIET)
    release = asyncio.Event()
    entered = asyncio.Event()

    def routes(app: FastAPI) -> None:
        @app.get("/noise")
        async def noise(request: Request) -> dict[str, bool]:
            heard_nothing(request.scope)
            entered.set()
            await release.wait()
            return {"ok": True}

        @app.get("/turn")
        async def turn() -> dict[str, bool]:
            return {"ok": True}

    transport = httpx.ASGITransport(app=_app(gate, routes))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.get("/noise"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        await client.get("/turn")
        assert gate.busy.is_set()  # the noise is still in flight
        release.set()
        await asyncio.wait_for(pending, timeout=5)

    assert not gate.is_idle(_T0 + _QUIET - timedelta(seconds=1))
    assert gate.is_idle(_T0 + _QUIET)


@pytest.mark.api
async def test_a_client_that_hangs_up_mid_response_still_frees_the_gate() -> None:
    """A cancelled request (the client left) runs the same `finally`."""
    gate = _gate()
    entered = asyncio.Event()

    def routes(app: FastAPI) -> None:
        @app.get("/never")
        async def never() -> None:
            entered.set()
            await asyncio.Event().wait()

    transport = httpx.ASGITransport(app=_app(gate, routes))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.get("/never"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert gate.busy.is_set()

        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    assert not gate.busy.is_set()


@pytest.mark.api
def test_a_413_from_the_body_limit_still_finishes_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The middleware wraps the body limit, so a rejected request is counted in and out."""
    gate = Mock(wraps=_gate())
    monkeypatch.setattr(main, "idle_gate", gate)
    monkeypatch.setattr(settings, "max_request_body_bytes", 10)
    app = main.create_app(Settings(memory_enabled=False))

    # No `with`: the real lifespan (models, database) must not run here.
    response = TestClient(app).post("/chat", content=b"x" * 100)

    assert response.status_code == 413
    gate.request_started.assert_called_once_with()
    gate.request_finished.assert_called_once_with()
    assert not gate.busy.is_set()


@pytest.mark.api
def test_create_app_wires_the_gate_and_leaves_the_probes_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = Mock(wraps=_gate())
    monkeypatch.setattr(main, "idle_gate", gate)
    app = main.create_app(Settings(memory_enabled=False))

    client = TestClient(app)  # no `with`: the real lifespan must not run here
    client.get("/health")
    gate.request_started.assert_not_called()
    client.get("/no-such-route")

    gate.request_started.assert_called_once_with()


# --- the lifespan -------------------------------------------------------------------------


async def _enter_and_leave(
    monkeypatch: pytest.MonkeyPatch, observe: Callable[[IdleGate], Awaitable[None]]
) -> IdleGate:
    gate = _gate()
    monkeypatch.setattr(main, "idle_gate", gate)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    app = main.create_app(_LIFESPAN_SETTINGS)
    async with main.lifespan(app):
        await observe(gate)
    return gate


@pytest.mark.api
async def test_the_lifespan_arms_the_gate_while_serving_and_disarms_it_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[bool] = []

    async def observe(gate: IdleGate) -> None:
        # Armed: a moment after the start the quiet period has not passed.
        seen.append(gate.is_idle(datetime.now(UTC)))

    gate = await _enter_and_leave(monkeypatch, observe)

    assert seen == [False]
    assert gate.is_idle(datetime.now(UTC))


@pytest.mark.api
async def test_the_gate_is_armed_when_the_conversation_job_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first tick runs as soon as the job starts, so the gate must already be counting."""
    gate = _gate()
    armed_at_start: list[bool] = []
    monkeypatch.setattr(main, "idle_gate", gate)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    for name in ("open_db", "close_db", "run_migrations"):
        monkeypatch.setattr(main, name, AsyncMock())
    monkeypatch.setattr(main.deletion_register, "replay_register", AsyncMock(return_value=0))
    monkeypatch.setattr(main.candidates, "reset_for_startup", AsyncMock())
    monkeypatch.setattr(main.retention, "start_background_job", Mock())
    monkeypatch.setattr(main.retention, "stop_background_job", AsyncMock())
    monkeypatch.setattr(main.conversation_jobs, "stop_background_job", AsyncMock())
    monkeypatch.setattr(
        main.conversation_jobs,
        "start_background_job",
        lambda _client: armed_at_start.append(not gate.is_idle(datetime.now(UTC))),
    )
    app = main.create_app(
        _LIFESPAN_SETTINGS.model_copy(
            update={
                "memory_enabled": True,
                "conversation_record_enabled": True,
                "brain_db_path": tmp_path / "order.db",
            }
        )
    )

    async with main.lifespan(app):
        pass

    assert armed_at_start == [True]
