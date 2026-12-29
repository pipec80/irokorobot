"""The lifespan starts the conversation job only with the record switch on (Plan 0076 Task 10)."""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from server.main import create_app, lifespan
from server.settings import Settings

from server import main

pytestmark = pytest.mark.unit


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Stub every start-up side effect; return the conversation job's start seam."""
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    monkeypatch.setattr(main, "open_db", AsyncMock())
    monkeypatch.setattr(main, "close_db", AsyncMock())
    monkeypatch.setattr(main, "run_migrations", AsyncMock())
    monkeypatch.setattr(main.deletion_register, "replay_register", AsyncMock(return_value=0))
    monkeypatch.setattr(main.candidates, "reset_for_startup", AsyncMock())
    monkeypatch.setattr(main.retention, "start_background_job", Mock())
    monkeypatch.setattr(main.retention, "stop_background_job", AsyncMock())
    start = Mock()
    monkeypatch.setattr(main.conversation_jobs, "start_background_job", start)
    monkeypatch.setattr(main.conversation_jobs, "stop_background_job", AsyncMock())
    return start


@pytest.mark.parametrize("record_on", [True, False])
async def test_the_lifespan_starts_the_job_only_with_the_record_switch_on(
    stubbed: Mock, tmp_path: Path, record_on: bool
) -> None:
    app = create_app(
        Settings(
            memory_enabled=True,
            conversation_record_enabled=record_on,
            brain_db_path=tmp_path / "lifespan.db",
        )
    )

    async with lifespan(app):
        pass

    assert stubbed.called is record_on


@pytest.mark.parametrize("recall_on", [True, False])
async def test_the_lifespan_warms_the_embedding_model_only_with_recall_on(
    stubbed: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recall_on: bool
) -> None:
    """Plan 0078: the first recall after a restart does not pay the cold load."""
    warm = AsyncMock()
    monkeypatch.setattr(main.recall_index, "warm_up", warm)
    app = create_app(
        Settings(
            memory_enabled=True,
            conversation_record_enabled=True,
            recall_enabled=recall_on,
            brain_db_path=tmp_path / "lifespan.db",
        )
    )

    async with lifespan(app):
        pass

    assert warm.await_count == int(recall_on)


@pytest.mark.parametrize(
    "memory_on, documents_on, queue_on, started",
    [
        (True, True, True, True),
        (True, True, False, False),
        (True, False, True, False),
        (False, True, True, False),
        (False, False, False, False),
    ],
)
async def test_the_lifespan_starts_the_document_queue_only_with_memory_documents_and_its_switch(
    stubbed: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_on: bool,
    documents_on: bool,
    queue_on: bool,
    started: bool,
) -> None:
    """Plan 0093 Task 5: never without the memory it writes to, nor for documents that are off."""
    start, stop = Mock(), AsyncMock()
    monkeypatch.setattr(main.document_queue, "start_queue", start)
    monkeypatch.setattr(main.document_queue, "stop_queue", stop)
    app = create_app(
        Settings(
            memory_enabled=memory_on,
            documents_enabled=documents_on,
            document_queue_enabled=queue_on,
            brain_db_path=tmp_path / "lifespan.db",
        )
    )

    async with lifespan(app):
        assert start.called is started
        assert stop.await_count == 0

    assert stop.await_count == int(started)


async def test_the_lifespan_starts_the_document_queue_after_the_register_replay(
    stubbed: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        main.deletion_register,
        "replay_register",
        AsyncMock(side_effect=lambda: order.append("replay")),
    )
    monkeypatch.setattr(main.document_queue, "start_queue", lambda **_kwargs: order.append("queue"))
    monkeypatch.setattr(main.document_queue, "stop_queue", AsyncMock())
    app = create_app(
        Settings(
            memory_enabled=True,
            documents_enabled=True,
            document_queue_enabled=True,
            brain_db_path=tmp_path / "lifespan.db",
        )
    )

    async with lifespan(app):
        pass

    assert order == ["replay", "queue"]


async def test_the_lifespan_hands_the_queue_the_server_s_own_whisper_and_its_http_client(
    stubbed: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0031 decision 11: the queue never imports the speech module, the lifespan injects it.

    The same goes for the lifespan's shared HTTP client (the store fits sections with it): the
    queue builds none of its own.
    """
    start = Mock()
    monkeypatch.setattr(main.document_queue, "start_queue", start)
    monkeypatch.setattr(main.document_queue, "stop_queue", AsyncMock())
    app = create_app(
        Settings(
            memory_enabled=True,
            documents_enabled=True,
            document_queue_enabled=True,
            brain_db_path=tmp_path / "lifespan.db",
        )
    )

    async with lifespan(app):
        shared = app.state.resources.http_client

    start.assert_called_once_with(
        transcribe=main.stt.transcribe_recording_window, http_client=shared
    )
