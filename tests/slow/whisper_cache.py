"""The one legitimate reason for a slow Whisper test to skip: the model is not on disk."""

from pathlib import Path

import pytest
from server.settings import settings


def whisper_is_cached() -> bool:
    """Whether the configured Whisper model is on disk, weights included.

    A download cut half way leaves a snapshot folder without ``model.bin``, and loading it
    would fetch the rest.
    """
    from faster_whisper.utils import download_model  # noqa: PLC0415 - deferred heavy import
    from huggingface_hub.errors import LocalEntryNotFoundError  # noqa: PLC0415

    try:
        snapshot = download_model(settings.whisper_model, local_files_only=True)
    except LocalEntryNotFoundError:
        return False
    return (Path(snapshot) / "model.bin").is_file()


def skip_without_whisper() -> None:
    """Skip the running test rather than let it download the model."""
    if not whisper_is_cached():
        pytest.skip(f"Whisper model {settings.whisper_model!r} not cached on this machine")
