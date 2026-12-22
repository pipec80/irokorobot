"""Unit tests for server.settings and robot.settings."""

from pathlib import Path

from pydantic import ValidationError
import pytest
from robot.settings import Settings as RobotSettings
from server.settings import Settings as ServerSettings


@pytest.mark.unit
def test_server_settings_defaults_match_audio_contract() -> None:
    """Defaults must align with the documented audio contract and deploy target."""
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.whisper_model == "small"
    assert settings.whisper_language == "es"
    assert settings.whisper_compute_type == "int8"
    assert settings.whisper_device == "cpu"
    assert settings.piper_voice == "es_MX-ald-medium"
    assert settings.piper_use_cuda is False
    assert settings.models_dir == Path("models")
    assert settings.server_host == "127.0.0.1"
    assert settings.server_port == 8000
    assert settings.max_audio_upload_bytes == 10 * 1024 * 1024
    assert settings.max_image_upload_bytes == 5 * 1024 * 1024
    assert settings.max_audio_duration_s == 30.0


@pytest.mark.unit
def test_server_settings_llm_provider_default() -> None:
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.llm_provider == "ollama"


@pytest.mark.unit
def test_server_settings_rejects_nonlocal_llm_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud provider value must fail validation instead of selecting a fallback."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")

    with pytest.raises(ValidationError, match="llm_provider"):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.unit
def test_profile_card_position_defaults_to_with_memory_and_reads_the_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ServerSettings(_env_file=None).profile_card_position == "with_memory"  # type: ignore[call-arg]

    monkeypatch.setenv("PROFILE_CARD_POSITION", "before_language")

    assert ServerSettings(_env_file=None).profile_card_position == "before_language"  # type: ignore[call-arg]


@pytest.mark.unit
def test_profile_card_position_rejects_a_value_outside_the_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROFILE_CARD_POSITION", "after_everything")

    with pytest.raises(ValidationError, match="profile_card_position"):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.unit
def test_server_settings_reads_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    lan_host = ".".join(("0", "0", "0", "0"))
    monkeypatch.setenv("WHISPER_MODEL", "tiny")
    monkeypatch.setenv("PIPER_SPEED", "2.0")
    monkeypatch.setenv("SERVER_PORT", "9000")
    monkeypatch.setenv("SERVER_HOST", lan_host)
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.whisper_model == "tiny"
    assert settings.piper_speed == 2.0
    assert settings.server_port == 9000
    assert settings.server_host == lan_host


@pytest.mark.unit
def test_server_settings_ignores_unknown_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """extra='ignore' must let unrelated env vars pass without error."""
    monkeypatch.setenv("SOMETHING_COMPLETELY_UNRELATED", "hello")
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert not hasattr(settings, "something_completely_unrelated")


@pytest.mark.unit
def test_server_settings_rejects_multiple_workers() -> None:
    """Owner-unlock grants are process-local (Plan 0038) — reject at construction."""
    with pytest.raises(ValidationError, match="uvicorn_workers"):
        ServerSettings(_env_file=None, uvicorn_workers=2)  # type: ignore[call-arg]


@pytest.mark.unit
def test_server_settings_max_requests_defaults_to_unset() -> None:
    """The server must not self-terminate after a fixed request count by default."""
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.uvicorn_max_requests is None


@pytest.mark.unit
@pytest.mark.parametrize("port", [0, -1, 65536])
def test_server_settings_rejects_out_of_range_port(port: int) -> None:
    with pytest.raises(ValidationError, match="server_port"):
        ServerSettings(_env_file=None, server_port=port)  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize("value", [0, -1])
def test_server_settings_rejects_nonpositive_keep_alive_timeout(value: int) -> None:
    with pytest.raises(ValidationError, match="uvicorn_timeout_keep_alive"):
        ServerSettings(_env_file=None, uvicorn_timeout_keep_alive=value)  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize("value", [0, -1])
def test_server_settings_rejects_nonpositive_graceful_shutdown_timeout(value: int) -> None:
    with pytest.raises(ValidationError, match="uvicorn_timeout_graceful_shutdown"):
        ServerSettings(_env_file=None, uvicorn_timeout_graceful_shutdown=value)  # type: ignore[call-arg]


@pytest.mark.unit
def test_robot_settings_defaults() -> None:
    settings = RobotSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.server_url == "http://localhost:8000"
    assert settings.vad_engine == "silero"
    assert settings.vad_silence_threshold_rms == 100
    assert settings.vad_preroll_ms == 400
    assert settings.vad_silence_ms == 1200  # Plan 0069 C1 (was 800)
    assert settings.vad_upload_tail_ms == 300
    assert settings.vad_reply_silence_ms == 1600
    assert settings.reply_wait_s == 15.0
    assert settings.vad_model_path == Path("models/silero_vad.onnx")


@pytest.mark.unit
def test_robot_settings_reads_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVER_URL", "http://homelab:8000")
    settings = RobotSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.server_url == "http://homelab:8000"


@pytest.mark.unit
def test_speaker_model_cache_dir_defaults_under_models_dir() -> None:
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.speaker_model_cache_dir == settings.models_dir / "speechbrain"


@pytest.mark.unit
def test_speaker_model_cache_dir_follows_a_relocated_models_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODELS_DIR", "other-models")
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.speaker_model_cache_dir == Path("other-models") / "speechbrain"


@pytest.mark.unit
def test_speaker_model_cache_dir_explicit_override_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODELS_DIR", "other-models")
    monkeypatch.setenv("SPEAKER_MODEL_CACHE_DIR", "custom/speaker-cache")
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.speaker_model_cache_dir == Path("custom/speaker-cache")


@pytest.mark.unit
def test_the_vision_model_settings_are_neutral_by_default() -> None:
    """Plan 0089 D-12: unset, the vision calls send exactly what they sent before."""
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.vlm_image_max_side is None
    assert settings.vlm_num_ctx is None
    assert settings.vlm_num_predict_scene is None
    assert settings.vlm_num_predict_reading is None
    assert settings.vlm_keep_alive is None


@pytest.mark.unit
def test_the_vision_model_settings_read_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLM_IMAGE_MAX_SIDE", "768")
    monkeypatch.setenv("VLM_NUM_CTX", "4096")
    monkeypatch.setenv("VLM_NUM_PREDICT_SCENE", "120")
    monkeypatch.setenv("VLM_NUM_PREDICT_READING", "400")
    monkeypatch.setenv("VLM_KEEP_ALIVE", "30m")
    settings = ServerSettings(_env_file=None)  # type: ignore[call-arg]
    assert (settings.vlm_image_max_side, settings.vlm_num_ctx) == (768, 4096)
    assert (settings.vlm_num_predict_scene, settings.vlm_num_predict_reading) == (120, 400)
    assert settings.vlm_keep_alive == "30m"


@pytest.mark.unit
@pytest.mark.parametrize("name", ["VLM_IMAGE_MAX_SIDE", "VLM_NUM_CTX", "VLM_NUM_PREDICT_SCENE"])
def test_a_vision_model_size_must_be_positive(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, "0")
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize("value", ["10 min", "-1", "forever", "10x"])
def test_a_keep_alive_ollama_would_refuse_is_rejected_at_start(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of plan 0089: a typo would otherwise fail every vision call, quietly."""
    monkeypatch.setenv("VLM_KEEP_ALIVE", value)
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "300", "500ms", "30s", "10m", "1h"])
def test_a_keep_alive_ollama_accepts_is_kept(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLM_KEEP_ALIVE", value)
    assert ServerSettings(_env_file=None).vlm_keep_alive == value  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize(
    "name, value",
    [("VLM_IMAGE_MAX_SIDE", "1281"), ("VLM_NUM_CTX", "65537"), ("VLM_NUM_PREDICT_READING", "8193")],
)
def test_a_vision_size_beyond_its_bound_is_rejected(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["inf", "3601", "1e12"])
def test_the_document_backfill_budget_has_a_limit(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0094 final review: an endless budget made every tick fail at its deadline."""
    monkeypatch.setenv("DOCUMENT_BACKFILL_BUDGET_S", value)

    with pytest.raises(ValidationError, match="document_backfill_budget_s"):
        ServerSettings(_env_file=None)  # type: ignore[call-arg]  # pydantic-settings' own argument
