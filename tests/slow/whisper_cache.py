"""The one legitimate reason for a slow Whisper test to skip: the model is not on disk."""

from server.settings import settings


def whisper_is_cached() -> bool:
    """Whether the configured Whisper model is on disk (the one legitimate reason to skip)."""
    from faster_whisper.utils import download_model  # noqa: PLC0415 - deferred heavy import
    from huggingface_hub.errors import LocalEntryNotFoundError  # noqa: PLC0415

    try:
        download_model(settings.whisper_model, local_files_only=True)
    except LocalEntryNotFoundError:
        return False
    return True
