"""The libraries held at WARNING: aiosqlite (ADR 0021 decision 12) and httpx (Plan 0095, F-10)."""

from collections.abc import Generator
import logging

import pytest
from server.logging_setup import configure_logging
from server.settings import Settings, settings

pytestmark = pytest.mark.unit


@pytest.fixture
def _restore_logging() -> Generator[None, None, None]:
    """Configure logging again from the process settings after the test."""
    yield
    configure_logging(settings)


@pytest.mark.usefixtures("_restore_logging")
def test_the_sql_driver_is_held_at_warning_even_when_the_app_logs_debug() -> None:
    """At DEBUG aiosqlite prints each statement with its parameters: a taste would be logged."""
    configure_logging(Settings(log_level="DEBUG", log_to_file=False))

    assert logging.getLogger().getEffectiveLevel() == logging.DEBUG
    assert logging.getLogger("aiosqlite").getEffectiveLevel() == logging.WARNING


@pytest.mark.usefixtures("_restore_logging")
@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_httpx_speaks_only_on_a_warning(level: str) -> None:
    """At INFO httpx prints one line per embedding, hundreds while a document is stored."""
    configure_logging(Settings(log_level=level, log_to_file=False))

    httpx_logger = logging.getLogger("httpx")
    assert not httpx_logger.isEnabledFor(logging.INFO)
    assert httpx_logger.isEnabledFor(logging.WARNING)
    assert httpx_logger.propagate
