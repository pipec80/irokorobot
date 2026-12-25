"""Unit tests of the server's start: the one-worker invariant and the Ollama probe."""

import logging
from unittest.mock import AsyncMock

import pytest
from server.main import lifespan
from server.settings import settings

from server import main


@pytest.mark.unit
async def test_lifespan_refuses_to_start_with_more_than_one_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner-unlock grants are process-local — multi-worker must fail loudly.

    Asserted before any model preload so this test never touches Whisper/Piper.
    """
    monkeypatch.setattr(settings, "uvicorn_workers", 2)
    monkeypatch.setattr(main.stt, "preload", lambda: pytest.fail("must not preload"))
    monkeypatch.setattr(main.tts, "preload", lambda: pytest.fail("must not preload"))

    with pytest.raises(RuntimeError, match="UVICORN_WORKERS must be 1"):
        async with lifespan(main.app):
            pass


@pytest.mark.unit
async def test_lifespan_accepts_exactly_one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented single-worker configuration must start normally."""
    monkeypatch.setattr(settings, "uvicorn_workers", 1)
    monkeypatch.setattr(settings, "memory_enabled", False)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)

    async with lifespan(main.app):
        pass


@pytest.mark.unit
@pytest.mark.parametrize("reachable", [True, False])
async def test_lifespan_probes_ollama_once_and_an_unreachable_one_never_stops_the_start(
    reachable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0064, D-6: the probe only warns; the server is ready either way."""
    probe = AsyncMock(return_value=reachable)
    monkeypatch.setattr(settings, "uvicorn_workers", 1)
    monkeypatch.setattr(settings, "memory_enabled", False)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    monkeypatch.setattr(main, "probe_ollama", probe)

    async with lifespan(main.app):
        assert main.app.state.ready is True
        client = main.app.state.resources.http_client

    probe.assert_awaited_once_with(client)


async def _online_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, *, reachable: bool
) -> logging.LogRecord:
    """Start and stop the server with no model, and return its ``ONLINE`` log record."""
    for switch in (
        "memory_enabled",
        "face_authentication_enabled",
        "speaker_authentication_enabled",
    ):
        monkeypatch.setattr(settings, switch, False)
    monkeypatch.setattr(settings, "uvicorn_workers", 1)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    monkeypatch.setattr(main, "probe_ollama", AsyncMock(return_value=reachable))
    caplog.set_level(logging.INFO, logger=main.__name__)

    async with lifespan(main.app):
        pass

    [record] = [r for r in caplog.records if "ONLINE" in r.getMessage()]
    return record


@pytest.mark.unit
@pytest.mark.parametrize(
    "url, address",
    [
        ("http://localhost:11434", "localhost:11434"),
        ("http://canary:s3cret@ollama.test:11434/private?key=s3cret", "ollama.test:11434"),
        # No host to name: the variable is named instead, never its value.
        ("canary:s3cret@ollama.test", "OLLAMA_URL"),
        ("http://[::1", "OLLAMA_URL"),
    ],
    ids=["default", "with-credentials", "no-scheme", "malformed"],
)
async def test_the_last_start_line_says_when_ollama_is_down(
    url: str,
    address: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "ollama_url", url)

    record = await _online_line(monkeypatch, caplog, reachable=False)

    assert record.levelno == logging.WARNING
    line = record.getMessage()
    assert f"Ollama no responde en {address}: levanta los servicios con «just services»" in line
    assert "canary" not in line
    assert "s3cret" not in line


@pytest.mark.unit
async def test_the_online_line_is_unchanged_when_ollama_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    record = await _online_line(monkeypatch, caplog, reachable=True)

    assert record.levelno == logging.INFO
    assert record.getMessage() == (
        f"OMNiBot server ONLINE ✅ — listening on http://{settings.server_host}:"
        f"{settings.server_port} | health: GET /health | memory: off | LLM: {settings.llm_provider}"
    )
