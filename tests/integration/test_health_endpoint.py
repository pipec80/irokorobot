"""Integration test for GET /health.

Does not enter the FastAPI lifespan context, so Whisper and Piper models are
NOT loaded. This keeps the test fast and independent of the homelab filesystem.
Ollama is always a double here: a transport that answers, or a local socket
that never does (Plan 0097).
"""

from collections.abc import AsyncGenerator
import logging
import socket
import time

import httpx
import pytest
from server.cognition.owner_authentication import owner_unlock_service
from server.main import app
from server.resources import AppResources
from server.settings import settings

pytestmark = pytest.mark.integration


@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    """The real app in the test's own event loop, without its lifespan."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server.test") as client:
        yield client


def _lifespan_client(monkeypatch: pytest.MonkeyPatch, http_client: httpx.AsyncClient) -> None:
    """Put *http_client* where the lifespan would have put its own."""
    resources = AppResources(http_client=http_client, owner_unlock_service=owner_unlock_service)
    monkeypatch.setattr(app.state, "resources", resources, raising=False)


@pytest.fixture
async def ollama_answers(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[None]:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"models": []}))
    async with httpx.AsyncClient(transport=transport) as http_client:
        _lifespan_client(monkeypatch, http_client)
        yield


@pytest.fixture
async def ollama_hangs(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[None]:
    """A port that takes the connection and never answers: only a deadline ends the wait."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        monkeypatch.setattr(settings, "ollama_url", f"http://127.0.0.1:{port}")
        async with httpx.AsyncClient(timeout=10) as http_client:
            _lifespan_client(monkeypatch, http_client)
            yield


@pytest.mark.usefixtures("ollama_answers")
async def test_health_says_ollama_is_up(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A developer's `.env` may enable vision: pin it for a deterministic body.
    monkeypatch.setattr(settings, "vision_enabled", False)

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"status": "ok", "vision_enabled": False, "ollama": "up"}


@pytest.mark.usefixtures("ollama_hangs")
async def test_health_stays_200_and_quick_when_ollama_hangs(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    started = time.perf_counter()
    response = await client.get("/health")

    assert (response.status_code, response.json()["ollama"]) == (200, "down")
    assert time.perf_counter() - started < 1.5
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_health_says_down_before_the_lifespan_made_a_client(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(app.state, "resources", raising=False)

    response = await client.get("/health")

    assert (response.status_code, response.json()["ollama"]) == (200, "down")


async def test_health_says_down_once_the_lifespan_closed_its_client(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that failed half way leaves the resources behind, with a closed client."""
    http_client = httpx.AsyncClient()
    await http_client.aclose()
    _lifespan_client(monkeypatch, http_client)

    response = await client.get("/health")

    assert (response.status_code, response.json()["ollama"]) == (200, "down")


@pytest.mark.usefixtures("ollama_answers")
async def test_health_reports_vision_enabled_from_settings(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operators read this field (the robot no longer does, Plan 0089): it reflects settings live."""
    monkeypatch.setattr(settings, "vision_enabled", True)

    response = await client.get("/health")

    assert response.json()["vision_enabled"] is True
