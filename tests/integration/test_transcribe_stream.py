"""Integration tests for POST /transcribe/stream."""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
import json
import logging
import time
from unittest.mock import AsyncMock, Mock
from uuid import UUID

from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
import httpx
import httpx2
import pytest
from server.claim_guard import REPLACEMENT
from server.cognition.identity import (
    ActivePersonContext,
    ActivePersonStatus,
    HouseholdRole,
    IdentityAssurance,
    IdentityEvidence,
    IdentityEvidenceSource,
)
from server.cognition.models import Confidence, ConfidenceBasis, KnowledgeStatus
from server.cognition.response_plan import InformationNeed, ResponsePlan, ResponseSource
from server.exceptions import LLMError, TTSError
from server.memory.candidate_types import CandidateChannel
from server.memory.continuity import ContinuityTurn
from server.routers import transcribe as transcribe_module
from server.schemas import ConversationTurn
from server.settings import settings
from server.text_turn import PreparedTextTurn
from server.user_emotion import classify_user_emotion

from server import llm, llm_streaming, pipeline, streaming, streaming_render, stt, tts


def _manual_active_person() -> ActivePersonContext:
    """Create explicit manual identity evidence for shared-stream tests."""
    resolved_at = datetime(2026, 8, 10, tzinfo=UTC)
    confidence = Confidence(
        score=1.0,
        basis=ConfidenceBasis.ASSERTED,
        calibrated=True,
        reason="Explicit local selection",
    )
    return ActivePersonContext(
        person_id=7,
        display_name="Paula",
        status=ActivePersonStatus.IDENTIFIED,
        confidence=confidence,
        role=HouseholdRole.UNKNOWN,
        evidence=(
            IdentityEvidence(
                evidence_id=UUID("11111111-1111-1111-1111-111111111111"),
                source=IdentityEvidenceSource.MANUAL,
                candidate_person_id=7,
                confidence=confidence,
                observed_at=resolved_at,
                reference="trusted-local-adapter",
            ),
        ),
        resolved_at=resolved_at,
    )


def _face_active_person() -> ActivePersonContext:
    """Create the owner as the face identifies them (ADR 0020), for proposal-scheduling tests."""
    resolved_at = datetime(2026, 8, 10, tzinfo=UTC)
    confidence = Confidence(
        score=1.0, basis=ConfidenceBasis.MEASURED, calibrated=True, reason="In-turn face match"
    )
    return ActivePersonContext(
        person_id=7,
        display_name="Paula",
        status=ActivePersonStatus.IDENTIFIED,
        confidence=confidence,
        role=HouseholdRole.OWNER,
        evidence=(
            IdentityEvidence(
                evidence_id=UUID("22222222-2222-2222-2222-222222222222"),
                source=IdentityEvidenceSource.FACE,
                candidate_person_id=7,
                confidence=confidence,
                observed_at=resolved_at,
                reference="in-turn-face-evidence",
            ),
        ),
        resolved_at=resolved_at,
        assurance=IdentityAssurance.BASIC,
    )


_USER_EMOTION = "joy"  # what the stubbed classifier decides for every turn unless a test says so
_FENCE = "`" * 3  # built, not written: this file also lives inside a Markdown code fence


@pytest.fixture(autouse=True)
def _mock_stt_and_tts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default: successful STT/TTS with canned answers; LLM set per test.

    The streamed reply is plain text (ADR 0018); the emotion event comes from the user's
    message, so the classifier is pinned to a non-neutral value to make the wire observable.
    """
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="hola robot"))
    monkeypatch.setattr(tts, "synthesize", AsyncMock(return_value=("QQ==", 10)))
    monkeypatch.setattr(streaming, "classify_user_emotion", lambda _text: _USER_EMOTION)

    async def local_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Hola. ¿Cómo estás?"

    monkeypatch.setattr(llm_streaming, "generate_response_stream", local_stream)


def _post_stream(client: TestClient, audio: bytes) -> httpx2.Response:
    """Post one WAV 16kHz, mono, int16 stream request."""
    return client.post(
        "/transcribe/stream",
        files={"audio": ("a.wav", audio, "audio/wav")},
    )


def _parse_ndjson(text: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in text.strip().split("\n") if line.strip()]


def _post_stream_with_deltas(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    audio: bytes,
    deltas: list[str],
) -> list[dict[str, object]]:
    """Feed fixed LLM stream deltas through one live POST /transcribe/stream call."""

    async def fake_generate(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        for delta in deltas:
            yield delta

    monkeypatch.setattr(llm_streaming, "generate_response_stream", fake_generate)
    response = _post_stream(client, audio)
    assert response.status_code == 200
    return _parse_ndjson(response.text)


def _is_nonnegative_int(value: object) -> bool:
    """Return whether one untyped NDJSON value is a valid timing value."""
    return isinstance(value, int) and value >= 0


@pytest.mark.integration
def test_stream_happy_path_emits_sentence_audio(
    client: TestClient, silence_wav_bytes: bytes
) -> None:
    """The local stream emits one audio event for each completed sentence."""
    response = _post_stream(client, silence_wav_bytes)
    assert response.status_code == 200
    events = _parse_ndjson(response.text)

    assert events[0] == {"type": "text_heard", "value": "hola robot"}
    assert events[1] == {"type": "emotion", "value": "joy"}
    audio_events = [e for e in events if e["type"] == "audio"]
    assert [e["text"] for e in audio_events] == ["Hola.", "¿Cómo estás?"]
    assert all(e["audio_base64"] == "QQ==" for e in audio_events)
    assert events[-1]["type"] == "done"
    for field in ("stt_ms", "llm_ms", "tts_ms", "total_ms"):
        duration = events[-1][field]
        assert isinstance(duration, (int, float))
        assert duration >= 0


@pytest.mark.integration
def test_stream_emits_one_emotion_before_the_first_audio_from_the_users_message(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0018: the emotion is the user's, decided from their words, never from the reply."""
    seen: list[str] = []

    def classify(text: str) -> str:
        seen.append(text)
        return "sadness"

    monkeypatch.setattr(streaming, "classify_user_emotion", classify)

    events = _parse_ndjson(_post_stream(client, silence_wav_bytes).text)

    assert seen == ["hola robot"]
    kinds = [event["type"] for event in events]
    assert kinds == ["text_heard", "emotion", "audio", "audio", "done"]
    assert events[1] == {"type": "emotion", "value": "sadness"}


@pytest.mark.integration
def test_stream_real_classifier_decides_an_explicit_feeling(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the real classifier an explicit statement of a feeling reaches the wire."""
    monkeypatch.setattr(streaming, "classify_user_emotion", classify_user_emotion)
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="Estoy triste."))

    async def local_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Lo siento mucho."

    monkeypatch.setattr(llm_streaming, "generate_response_stream", local_stream)

    events = _parse_ndjson(_post_stream(client, silence_wav_bytes).text)

    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[1] == {"type": "emotion", "value": "sadness"}


@pytest.mark.integration
def test_stream_http_tts_failure_ends_in_one_error_event_not_done(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 0041: a post-header TTS failure must never truncate the connection.

    The old contract let `TTSError` propagate out of the ASGI response,
    ending the stream by truncation. Now it must always end in exactly one
    `error` terminal event, then EOF — the HTTP status itself stays 200
    because headers were already sent.
    """
    monkeypatch.setattr(tts, "synthesize", AsyncMock(side_effect=TTSError("piper down")))

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert events[0] == {"type": "text_heard", "value": "hola robot"}
    assert events[1] == {"type": "emotion", "value": "joy"}
    assert events[-1]["type"] == "error"
    assert not any(e["type"] == "done" for e in events)
    assert events[-1]["code"] == "tts_failed"
    assert "piper" not in str(events[-1]["detail"])


@pytest.mark.integration
def test_stream_prepares_shared_voice_turn(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming keeps one fresh internal scope for preparation and recording."""
    scope = "interaction:stream-request"
    prepared = PreparedTextTurn("hola robot", scope, None, None, None)
    prepare = AsyncMock(return_value=prepared)
    record = Mock()
    new_scope = Mock(return_value=scope)
    monkeypatch.setattr(transcribe_module, "new_interaction_scope", new_scope, raising=False)
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(streaming, "record_text_turn", record)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    new_scope.assert_called_once_with()
    assert prepare.await_args is not None
    assert prepare.await_args.args == ("hola robot", scope)
    assert record.call_args.args == ("hola robot", "Hola. ¿Cómo estás?")
    assert callable(record.call_args.kwargs["schedule_proposal"])


@pytest.mark.integration
def test_stream_answers_current_date_without_legacy_generation(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deterministic stream response must bypass prompt preparation and LLM output."""
    prepared = PreparedTextTurn("¿Qué fecha es hoy?", "interaction:date", None, None, None)
    prepare = AsyncMock(return_value=prepared)
    record = Mock()

    async def legacy_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Respuesta legacy."

    llm_stream = Mock(side_effect=legacy_stream)
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Qué fecha es hoy?"))
    synthesize = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(transcribe_module, "_today", lambda: date(2026, 8, 12))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(llm_streaming, "generate_response_stream", llm_stream)
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert events[0] == {"type": "text_heard", "value": "¿Qué fecha es hoy?"}
    assert events[1] == {"type": "emotion", "value": "neutral"}
    assert events[2]["type"] == "audio"
    assert events[2]["text"] == "Hoy es miércoles 12 de agosto de 2026."
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    timings = events[-1]
    assert all(
        _is_nonnegative_int(timings[field]) for field in ("stt_ms", "llm_ms", "tts_ms", "total_ms")
    )
    assert events[-1]["type"] == "done"
    synthesize.assert_awaited_once_with("Hoy es miércoles 12 de agosto de 2026.")
    prepare.assert_not_awaited()
    llm_stream.assert_not_called()
    record.assert_not_called()


@pytest.mark.integration
def test_stream_tells_the_time_from_the_clock(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The streaming route answers the time with memory off and no model call."""
    prepare = AsyncMock()
    llm_stream = Mock()
    synthesize = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Qué hora es?"))
    monkeypatch.setattr(settings, "memory_enabled", False)
    monkeypatch.setattr(
        transcribe_module,
        "household_now",
        lambda: datetime.fromisoformat("2026-12-24T09:05:00-03:00"),
    )
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(llm_streaming, "generate_response_stream", llm_stream)
    monkeypatch.setattr(tts, "synthesize", synthesize)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[2]["text"] == "Son las nueve y cinco de la mañana."
    synthesize.assert_awaited_once_with("Son las nueve y cinco de la mañana.")
    prepare.assert_not_awaited()
    llm_stream.assert_not_called()


@pytest.mark.integration
def test_stream_supervised_date_alias_avoids_llm(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 0021: a reviewed STT corruption of the date request stays deterministic."""
    prepare = AsyncMock()
    record = Mock()

    async def legacy_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Respuesta legacy."

    llm_stream = Mock(side_effect=legacy_stream)
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="Me dice la fecha actual."))
    synthesize = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(transcribe_module, "_today", lambda: date(2026, 8, 17))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(llm_streaming, "generate_response_stream", llm_stream)
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[2]["text"] == "Hoy es lunes 17 de agosto de 2026."
    assert events[-1]["llm_ms"] == 0
    synthesize.assert_awaited_once_with("Hoy es lunes 17 de agosto de 2026.")
    prepare.assert_not_awaited()
    llm_stream.assert_not_called()
    record.assert_not_called()


@pytest.mark.integration
def test_stream_ambiguous_date_alias_avoids_llm(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 0021: a reviewed ambiguous STT corruption asks for clarification, not the LLM."""
    prepare = AsyncMock()
    record = Mock()

    async def legacy_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Respuesta legacy."

    llm_stream = Mock(side_effect=legacy_stream)
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Qué vía es hoy?"))
    synthesize = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(transcribe_module, "_today", lambda: date(2026, 8, 17))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(llm_streaming, "generate_response_stream", llm_stream)
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[2]["text"] == (
        "No entendí si preguntas por la fecha actual o por información personal. "
        "¿Podrías reformularlo?"
    )
    assert events[-1]["llm_ms"] == 0
    prepare.assert_not_awaited()
    llm_stream.assert_not_called()
    record.assert_not_called()


def _deterministic_date_plan() -> ResponsePlan:
    """Build a minimal deterministic plan for direct stream_response_plan calls."""
    return ResponsePlan(
        need=InformationNeed.CURRENT_DATE,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response="Hoy es 2026-08-21.",
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_response_plan_marks_consumed_only_on_terminal_done() -> None:
    """Plan 0027 Task 2: authentication_consumed reaches only the final done event."""
    events = [
        json.loads(line)
        async for line in streaming.stream_response_plan(
            text_heard="¿qué fecha es hoy?",
            plan=_deterministic_date_plan(),
            stt_ms=5,
            request_start=time.perf_counter(),
            authentication_consumed=True,
        )
    ]

    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    for event in events[:-1]:
        assert "authentication_consumed" not in event
    assert events[-1]["authentication_consumed"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_response_plan_defaults_consumed_false() -> None:
    """Every existing call site omits the keyword and must keep defaulting to false."""
    events = [
        json.loads(line)
        async for line in streaming.stream_response_plan(
            text_heard="¿qué fecha es hoy?",
            plan=_deterministic_date_plan(),
            stt_ms=5,
            request_start=time.perf_counter(),
        )
    ]

    assert events[-1]["authentication_consumed"] is False


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("need", [InformationNeed.DOCUMENT, InformationNeed.PAPER_QUESTION])
async def test_stream_speaks_the_units_in_words_and_carries_the_written_text(
    need: InformationNeed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0092 Task 14: the audio is synthesized from the spoken string; the NDJSON `text`
    stays the plan's response (the API contract does not change)."""
    tts_mock = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(tts, "synthesize", tts_mock)
    plan = ResponsePlan(
        need=need,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response="Según Canario Uno: tome 500 mg c/8 h VO.",
    )

    events = [
        json.loads(line)
        async for line in streaming.stream_response_plan(
            text_heard="¿cuánto tomo?", plan=plan, stt_ms=5, request_start=time.perf_counter()
        )
    ]

    tts_mock.assert_awaited_once_with(
        "Según Canario Uno: tome quinientos miligramos cada ocho horas por vía oral."
    )
    audio = next(event for event in events if event["type"] == "audio")
    assert audio["text"] == "Según Canario Uno: tome 500 mg c/8 h VO."


@pytest.mark.integration
def test_stream_denies_private_household_request_before_legacy_generation(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public stream must audit and deny protected data before generation."""
    prepared = PreparedTextTurn(
        "¿Cómo se llaman mis hijos?", "interaction:private", None, None, None
    )
    prepare = AsyncMock(return_value=prepared)
    record = Mock()

    async def legacy_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Respuesta legacy."

    llm_stream = Mock(side_effect=legacy_stream)
    audit = AsyncMock()
    synthesize = AsyncMock(return_value=("AAAA", 42))
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Cómo se llaman mis hijos?"))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(transcribe_module, "record_authorization_decision", audit)
    monkeypatch.setattr(llm_streaming, "generate_response_stream", llm_stream)
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert events[0] == {"type": "text_heard", "value": "¿Cómo se llaman mis hijos?"}
    assert events[1] == {"type": "emotion", "value": "neutral"}
    assert events[2]["type"] == "audio"
    assert "información familiar privada" in str(events[2]["text"])
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    timings = events[-1]
    assert all(
        _is_nonnegative_int(timings[field]) for field in ("stt_ms", "llm_ms", "tts_ms", "total_ms")
    )
    assert events[-1]["type"] == "done"
    synthesize.assert_awaited_once_with(str(events[2]["text"]))
    audit.assert_awaited_once()
    audit_call = audit.await_args
    assert audit_call is not None
    request, decision = audit_call.args
    assert request.actor.person_id is None
    assert request.target_person_id is None
    assert "Joaquín" not in repr((request, decision))
    assert "Paula" not in repr((request, decision))
    prepare.assert_not_awaited()
    llm_stream.assert_not_called()
    record.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("vision_enabled", [True, False])
def test_stream_scene_request_always_gets_the_fixed_unavailable_plan(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    vision_enabled: bool,
) -> None:
    """With no frame in the request, a scene is unavailable whatever VISION_ENABLED says.

    Plan 0089 Task 8: since the scene is described from the turn's own frame, this request
    carries none, so the fixed phrase is the honest answer (``test_stream_scene.py`` covers the
    frame).
    """
    prepare = AsyncMock()
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Qué ves?"))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)
    monkeypatch.setattr(settings, "vision_enabled", vision_enabled)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert str(events[2]["text"]) == "Ahora mismo no puedo mirar desde este canal."
    prepare.assert_not_awaited()


@pytest.mark.integration
def test_stream_active_identity_denies_without_fresh_evidence(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public stream actor is always unknown, so identity stays unconfirmed."""
    prepare = AsyncMock()
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="¿Quién soy?"))
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert str(events[2]["text"]) == "Todavía no puedo confirmar quién eres."
    prepare.assert_not_awaited()


@pytest.mark.integration
def test_stream_biometric_enrollment_rejected_without_camera_or_legacy(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unequivocal enrollment cue is rejected without camera, model, or legacy text."""
    prepare = AsyncMock()
    monkeypatch.setattr(
        stt, "transcribe", AsyncMock(return_value="Aprende mi cara, soy PersonaDePrueba")
    )
    monkeypatch.setattr(transcribe_module, "prepare_text_turn", prepare)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    events = _parse_ndjson(response.text)
    assert str(events[2]["text"]) == (
        "Todavía no puedo registrar rostros: hace falta administración local y consentimiento."
    )
    prepare.assert_not_awaited()


@pytest.mark.integration
def test_unresolved_stream_does_not_load_entity_hotwords(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolved stream must not query persistent names before STT."""
    list_names = AsyncMock(return_value=["Paula"])
    stt_mock = AsyncMock(return_value="hola robot")
    monkeypatch.setattr(pipeline, "list_entity_names", list_names)
    monkeypatch.setattr(stt, "transcribe", stt_mock)
    monkeypatch.setattr(settings, "memory_enabled", True)

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    list_names.assert_not_awaited()
    assert stt_mock.await_args_list[-1].kwargs["extra_hotwords"] == []


@pytest.mark.integration
def test_a_short_reply_request_biases_the_recognizer_and_nothing_else(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 0067 D-4: the flag only chooses the fixed reply hotwords; no persistent names."""
    list_names = AsyncMock(return_value=["Paula"])
    stt_mock = AsyncMock(return_value="hola robot")
    monkeypatch.setattr(pipeline, "list_entity_names", list_names)
    monkeypatch.setattr(stt, "transcribe", stt_mock)
    monkeypatch.setattr(settings, "memory_enabled", True)

    response = client.post(
        "/transcribe/stream",
        files={"audio": ("a.wav", silence_wav_bytes, "audio/wav")},
        data={"short_reply": "true"},
    )

    assert response.status_code == 200
    list_names.assert_not_awaited()
    hotwords = stt_mock.await_args_list[-1].kwargs["extra_hotwords"]
    assert hotwords == list(stt.SHORT_REPLY_HOTWORDS)
    assert {"sí", "no", "acepto", "autorizo", "guárdala"} <= set(hotwords)


@pytest.mark.integration
def test_a_short_reply_request_that_is_not_an_answer_is_the_ordinary_turn(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flagged reply that is an ordinary question gets exactly the unflagged events."""

    async def fake_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Hola, qué gusto."

    monkeypatch.setattr(llm_streaming, "generate_response_stream", fake_stream)
    monkeypatch.setattr(stt, "transcribe", AsyncMock(return_value="hola robot"))
    timing = {"stt_ms", "llm_ms", "tts_ms", "total_ms"}

    def _events(data: dict[str, str]) -> list[dict[str, object]]:
        response = client.post(
            "/transcribe/stream",
            files={"audio": ("a.wav", silence_wav_bytes, "audio/wav")},
            data=data,
        )
        assert response.status_code == 200
        return [
            {k: v for k, v in event.items() if k not in timing}
            for event in _parse_ndjson(response.text)
        ]

    assert _events({"short_reply": "true"}) == _events({})


@pytest.mark.integration
def test_stream_happy_path_ollama_streams_multiple_deltas(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        for delta in ("Hola. ", "¿Cómo", " estás?"):
            yield delta

    monkeypatch.setattr(llm_streaming, "generate_response_stream", fake_stream)
    response = _post_stream(client, silence_wav_bytes)
    assert response.status_code == 200
    events = _parse_ndjson(response.text)

    assert events[0] == {"type": "text_heard", "value": "hola robot"}
    assert events[1] == {"type": "emotion", "value": "joy"}
    audio_events = [e for e in events if e["type"] == "audio"]
    assert [e["text"] for e in audio_events] == ["Hola.", "¿Cómo estás?"]
    assert events[-1]["type"] == "done"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_uses_local_deltas_after_invalid_runtime_provider_mutation(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming must stay local even when a caller corrupts the provider field."""
    prepared = PreparedTextTurn("hola", "public-turn", None, None, None)

    async def local_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Hola."

    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(llm_streaming, "generate_response_stream", local_stream)
    monkeypatch.delattr(llm, "generate_response")

    deltas = [delta async for delta in streaming._text_deltas(http_client, prepared)]

    assert deltas == ["Hola."]


def _assert_audible_protocol_fallback(events: list[dict[str, object]]) -> None:
    """Assert the mandatory P0-C6 fallback shape shared by every invalid-output test."""
    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[1]["value"] == "neutral"
    assert events[2]["text"] == settings.llm_fallback_phrase
    duration = events[2]["duration_ms"]
    assert isinstance(duration, int)
    assert duration > 0
    done = events[-1]
    tts_ms = done["tts_ms"]
    assert isinstance(tts_ms, int)
    assert tts_ms > 0


@pytest.mark.integration
def test_stream_hybrid_json_uses_audible_protocol_fallback(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The observed 2026-08-17 hybrid output must speak fallback, never silence."""
    deltas = ['{"response": "¡Qué emocionante!", "emotion": "joy"}']
    record = Mock()
    synthesize = AsyncMock(return_value=("QQ==", 10))
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)
    _assert_audible_protocol_fallback(events)
    synthesize.assert_awaited_once_with(settings.llm_fallback_phrase)
    record.assert_not_called()


@pytest.mark.integration
def test_stream_structured_body_uses_audible_protocol_fallback(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that is a JSON object (the classic contract leaking in) is invalid output."""
    deltas = ['{"response": "hola"}']
    record = Mock()
    synthesize = AsyncMock(return_value=("QQ==", 10))
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)
    _assert_audible_protocol_fallback(events)
    synthesize.assert_awaited_once_with(settings.llm_fallback_phrase)
    record.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize(
    "deltas",
    [
        ["EMOTION:joy\nHola. ¿Cómo estás?"],
        ["EMOTION:", "joy\nHola."],
        ["emotion: joy Hola."],
        ["EMOTION:ale"],
        ["EMO", "TION:joy\nHola."],
        [f"{_FENCE}json\n", '{"response": "hola"}\n', _FENCE],
        [_FENCE[:2], _FENCE[2:] + "json\n{}"],
        ["[1, 2]"],
    ],
)
def test_stream_reply_that_starts_with_a_tag_or_structure_falls_back(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    deltas: list[str],
) -> None:
    """Decision D-6: a tag at the start, JSON or a code fence is never spoken or recorded."""
    record = Mock()
    synthesize = AsyncMock(return_value=("QQ==", 10))
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)
    _assert_audible_protocol_fallback(events)
    synthesize.assert_awaited_once_with(settings.llm_fallback_phrase)
    record.assert_not_called()


@pytest.mark.integration
def test_stream_empty_model_output_uses_audible_protocol_fallback(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model producing nothing at all must still end audibly, not silently."""
    record = Mock()
    synthesize = AsyncMock(return_value=("QQ==", 10))
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, [])
    _assert_audible_protocol_fallback(events)
    synthesize.assert_awaited_once_with(settings.llm_fallback_phrase)
    record.assert_not_called()


@pytest.mark.integration
def test_stream_whitespace_only_uses_audible_protocol_fallback(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply made only of whitespace is an empty stream, spoken as fallback."""
    record = Mock()
    synthesize = AsyncMock(return_value=("QQ==", 10))
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(tts, "synthesize", synthesize)
    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, ["  ", "\n   "])
    _assert_audible_protocol_fallback(events)
    synthesize.assert_awaited_once_with(settings.llm_fallback_phrase)
    record.assert_not_called()


@pytest.mark.integration
def test_every_done_has_prior_contract_valid_audio(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No matter how the model misbehaves, `done` always follows at least one audio event."""
    invalid_delta_cases = [
        ['{"response": "hola", "emotion": "joy"}'],
        ["EMOTION:joy\nHola."],
        ["EMOTION:ale"],
        [],
        ["   \n"],
        ["Hola. Luego EMOTION:anger. Adiós."],
        ["Hola. EMOTION:anger"],
    ]
    for deltas in invalid_delta_cases:
        events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)
        done_index = next(i for i, event in enumerate(events) if event["type"] == "done")
        audio_before_done = [event for event in events[:done_index] if event["type"] == "audio"]
        assert len(audio_before_done) >= 1, f"no audio before done for deltas={deltas!r}"


@pytest.mark.integration
def test_stream_invalid_output_is_not_logged_raw(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The raw invalid candidate text must never reach an INFO/WARN log line."""
    raw_marker = "¡Qué emocionante!"
    deltas = [f'{{"response": "{raw_marker}", "emotion": "joy"}}']
    caplog.set_level(logging.INFO)
    _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)
    for record in caplog.records:
        assert raw_marker not in record.getMessage()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_partial_llm_failure_preserves_audio_then_fallback(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider failure after one spoken sentence must preserve it, not re-announce emotion."""
    prepared = PreparedTextTurn("hola robot", "interaction:partial", None, None, None)
    record = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)

    async def partial_then_fail(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Hola. "
        raise LLMError("provider died mid-stream")

    monkeypatch.setattr(llm_streaming, "generate_response_stream", partial_then_fail)

    events = [
        json.loads(line)
        async for line in streaming.stream_pipeline(
            client=http_client,
            prepared=prepared,
            stt_ms=0,
            request_start=time.perf_counter(),
            schedule_proposal=lambda *_a, **_k: None,
        )
    ]

    assert [event["type"] for event in events] == [
        "text_heard",
        "emotion",
        "audio",
        "audio",
        "done",
    ]
    assert events[1]["value"] == "joy"
    audio_events = [event for event in events if event["type"] == "audio"]
    assert audio_events[0]["text"] == "Hola."
    assert audio_events[1]["text"] == settings.llm_fallback_phrase
    record.assert_not_called()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_protocol_fallback_tts_failure_has_no_done(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TTS failure while speaking the fallback must never yield a `done` line."""
    prepared = PreparedTextTurn("hola robot", "interaction:tts-fail", None, None, None)

    async def not_plain_text(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield '{"response": "hola"}'

    monkeypatch.setattr(llm_streaming, "generate_response_stream", not_plain_text)
    monkeypatch.setattr(tts, "synthesize", AsyncMock(side_effect=TTSError("piper down")))

    collected: list[str] = []
    with pytest.raises(TTSError):  # noqa: PT012 — must collect partial NDJSON lines before it raises
        async for line in streaming.stream_pipeline(
            client=http_client,
            prepared=prepared,
            stt_ms=0,
            request_start=time.perf_counter(),
            schedule_proposal=lambda *_a, **_k: None,
        ):
            collected.append(line)

    assert not any(json.loads(line)["type"] == "done" for line in collected)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stream_tts_failure_logs_tts_error_outcome(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A TTS failure must log outcome=tts_error before the exception propagates."""
    prepared = PreparedTextTurn("hola robot", "interaction:tts-fail-log", None, None, None)

    async def plain_text(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        yield "Hola sin problemas."

    monkeypatch.setattr(llm_streaming, "generate_response_stream", plain_text)
    monkeypatch.setattr(tts, "synthesize", AsyncMock(side_effect=TTSError("piper down")))
    caplog.set_level(logging.INFO, logger="server.streaming_render")

    with pytest.raises(TTSError):
        async for _line in streaming.stream_pipeline(
            client=http_client,
            prepared=prepared,
            stt_ms=0,
            request_start=time.perf_counter(),
            schedule_proposal=lambda *_a, **_k: None,
        ):
            pass

    assert any("Stream done: outcome=tts_error" in record.getMessage() for record in caplog.records)


@pytest.mark.integration
def test_stream_happy_path_logs_operational_metrics(
    client: TestClient,
    silence_wav_bytes: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A normal successful stream must log the done metrics with outcome=ok."""
    caplog.set_level(logging.INFO, logger="server.streaming_render")

    response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    assert any("Stream done: outcome=ok" in record.getMessage() for record in caplog.records)


@pytest.mark.integration
def test_stream_fallback_logs_operational_metrics(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An invalid-output fallback stream must log the done metrics with outcome=protocol_fallback."""
    caplog.set_level(logging.INFO, logger="server.streaming_render")

    _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, ['{"response": "hola"}'])

    assert any(
        "Stream done: outcome=protocol_fallback" in record.getMessage() for record in caplog.records
    )


@pytest.mark.integration
def test_stream_neutral_user_message_sends_the_neutral_emotion(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No explicit feeling in the user's words: the one emotion event is ``neutral``."""
    monkeypatch.setattr(streaming, "classify_user_emotion", lambda _text: "neutral")

    async def fake_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        for delta in ("¡Qué alegría!", " Hola."):
            yield delta

    monkeypatch.setattr(llm_streaming, "generate_response_stream", fake_stream)
    response = _post_stream(client, silence_wav_bytes)
    assert response.status_code == 200
    events = _parse_ndjson(response.text)

    assert events[0] == {"type": "text_heard", "value": "hola robot"}
    emotion_events = [e for e in events if e["type"] == "emotion"]
    assert emotion_events == [{"type": "emotion", "value": "neutral"}]
    audio_events = [e for e in events if e["type"] == "audio"]
    assert [e["text"] for e in audio_events] == ["¡Qué alegría!", "Hola."]
    assert events[-1]["type"] == "done"


@pytest.mark.integration
def test_stream_plain_reply_is_recorded_as_a_normal_turn(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fully spoken plain-text reply is recorded as one ordinary exchange (ADR 0020)."""
    record = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)

    events = _parse_ndjson(_post_stream(client, silence_wav_bytes).text)

    assert events[-1]["type"] == "done"
    assert record.call_args.args[1:] == ("Hola. ¿Cómo estás?",)


@pytest.mark.integration
def test_stream_a_sentence_that_claims_to_have_saved_is_replaced_everywhere(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0064: the model stores nothing, so the claim never reaches the wire, log or history."""
    record = Mock()
    spoken = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)
    monkeypatch.setattr(streaming_render, "log_spoken", spoken)
    deltas = ["Qué buen gusto. ", "Lo guardé en mi memoria. ", "¿Y qué más te gusta?"]

    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)

    audio_texts = [str(e["text"]) for e in events if e["type"] == "audio"]
    assert audio_texts == ["Qué buen gusto.", REPLACEMENT, "¿Y qué más te gusta?"]
    assert events[-1]["type"] == "done"
    assert [call.args[0] for call in spoken.call_args_list] == audio_texts
    assert record.call_args.args[1:] == (" ".join(audio_texts),)


@pytest.mark.integration
def test_stream_claims_in_different_deltas_collapse_into_one_replacement(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    deltas = ["Lo guardé. ", "Lo anoté. ", "Lo he registrado. ", "Hola."]

    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)

    assert [e["text"] for e in events if e["type"] == "audio"] == [REPLACEMENT, "Hola."]


@pytest.mark.integration
def test_stream_a_claim_in_the_unterminated_tail_is_replaced(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _post_stream_with_deltas(
        client, monkeypatch, silence_wav_bytes, ["Hola. ", "Lo guardé"]
    )

    assert [e["text"] for e in events if e["type"] == "audio"] == ["Hola.", REPLACEMENT]
    assert events[-1]["type"] == "done"


@pytest.mark.integration
def test_stream_the_fallback_phrase_reaches_the_wire_byte_for_byte(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard touches model text only: the robot's own phrases are never rewritten."""
    phrase = "Lo guardé, dame unos segundos."
    monkeypatch.setattr(settings, "llm_fallback_phrase", phrase)
    deltas = ['{"response": "Hola", "emotion": "joy"}']

    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)

    assert [e["text"] for e in events if e["type"] == "audio"] == [phrase]


def _assert_one_emotion_before_the_first_audio(events: list[dict[str, object]]) -> None:
    """The robot requires exactly one `emotion` event, and before any `audio` event."""
    kinds = [event["type"] for event in events]
    assert kinds.count("emotion") == 1
    assert kinds.index("emotion") < kinds.index("audio")
    assert kinds[-1] == "done"


@pytest.mark.integration
@pytest.mark.parametrize(
    "deltas, spoken_before_fallback",
    [
        (["Hola. ", "Luego EMOTION:anger. Adiós."], ["Hola."]),
        (["Hola. ", "Luego EMOTION:anger"], ["Hola."]),
        (["Hola. EMO", "TION:joy. Adiós."], ["Hola."]),
        (["Hola. ", "**EMOTION**: anger"], ["Hola."]),
        (["Hola. Luego EMOTION:anger. Adiós."], []),
        (["Hola. Luego EMOTION", ":anger. Adiós."], ["Hola."]),
    ],
)
def test_stream_a_tag_in_the_body_is_never_spoken_and_the_turn_is_not_recorded(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    deltas: list[str],
    spoken_before_fallback: list[str],
) -> None:
    """What was spoken stays, the tag never is, the fallback follows with one emotion event."""
    record = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)

    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)

    _assert_one_emotion_before_the_first_audio(events)
    spoken = [str(event["text"]) for event in events if event["type"] == "audio"]
    assert spoken == [*spoken_before_fallback, settings.llm_fallback_phrase]
    assert not any("EMOTION" in text.upper() for text in spoken)
    # The emotion is promoted with the first content that passes the start guards, so it is
    # already sent when a later sentence is rejected; a batch rejected on its own first content
    # promotes nothing and the fallback sends ``neutral`` (audit A-3).
    expected = _USER_EMOTION if spoken_before_fallback else "neutral"
    assert next(e for e in events if e["type"] == "emotion")["value"] == expected
    record.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("deltas", [["E"], ["`"], ["Emo"], ["``"]])
def test_stream_that_ends_inside_an_undecided_prefix_still_sends_the_emotion_first(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    deltas: list[str],
) -> None:
    """Audit A-2: the only path that sends ``emotion`` at the end of the stream.

    The reply never got past the undecided start, so the end-of-stream branch of
    ``_finalize_model_output`` must send the single ``emotion`` event before the tail audio
    (the robot raises on audio before emotion). The tail is ordinary text (ADR 0018).
    """
    record = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)

    events = _post_stream_with_deltas(client, monkeypatch, silence_wav_bytes, deltas)

    assert [event["type"] for event in events] == ["text_heard", "emotion", "audio", "done"]
    assert events[1]["value"] == _USER_EMOTION
    assert events[2]["text"] == deltas[0]
    record.assert_called_once()


@pytest.mark.integration
def test_stream_llm_failure_speaks_fallback_phrase(
    client: TestClient, silence_wav_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = Mock()

    async def failing_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        raise LLMError("ollama down")
        yield ""

    monkeypatch.setattr(llm_streaming, "generate_response_stream", failing_stream)
    monkeypatch.setattr(streaming, "record_text_turn", record)
    response = _post_stream(client, silence_wav_bytes)
    assert response.status_code == 200
    events = _parse_ndjson(response.text)

    assert events[0] == {"type": "text_heard", "value": "hola robot"}
    assert events[1] == {"type": "emotion", "value": "neutral"}
    audio_events = [e for e in events if e["type"] == "audio"]
    assert audio_events[-1]["text"] == settings.llm_fallback_phrase
    assert events[-1]["type"] == "done"
    record.assert_not_called()


@pytest.mark.integration
def test_stream_llm_connection_refused_logs_without_a_traceback(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unreachable Ollama is an expected, already-handled condition
    (P0-C6 speaks the fallback phrase) — it must log a short, actionable
    message, never a full httpx/httpcore traceback (Plan 0044 Task 6)."""

    async def failing_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        raise LLMError("LLM API call failed") from httpx.ConnectError("Connection refused")
        yield ""

    monkeypatch.setattr(llm_streaming, "generate_response_stream", failing_stream)

    with caplog.at_level(logging.WARNING, logger="server.streaming"):
        response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    audio_events = [e for e in _parse_ndjson(response.text) if e["type"] == "audio"]
    assert audio_events[-1]["text"] == settings.llm_fallback_phrase

    records = [r for r in caplog.records if r.name == "server.streaming"]
    assert records, "expected a log record for the LLM failure"
    assert all(r.exc_info is None for r in records), "must not log a traceback"


@pytest.mark.integration
def test_stream_llm_unexpected_failure_still_logs_a_traceback(
    client: TestClient,
    silence_wav_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A genuinely unexpected LLM failure (not a connectivity issue) must
    keep its full traceback — only the connectivity case gets quieter."""

    async def failing_stream(*_args: object, **_kwargs: object) -> AsyncIterator[str]:
        raise LLMError("malformed provider output")
        yield ""

    monkeypatch.setattr(llm_streaming, "generate_response_stream", failing_stream)

    with caplog.at_level(logging.WARNING, logger="server.streaming"):
        response = _post_stream(client, silence_wav_bytes)

    assert response.status_code == 200
    records = [r for r in caplog.records if r.name == "server.streaming"]
    assert records, "expected a log record for the LLM failure"
    assert any(r.exc_info is not None for r in records), "must keep the traceback"


@pytest.mark.integration
async def test_streaming_propagates_prepared_identity_history_and_recording_scope(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local stream receives prepared identity and history before recording."""
    active_person = _manual_active_person()
    history = [ConversationTurn(role="user", content="previous question")]
    prepared = PreparedTextTurn(
        "hola robot", "public-id", history, None, None, active_person, ContinuityTurn((), 7, 0)
    )
    streamed_kwargs: dict[str, object] = {}

    async def generate_stream(*_args: object, **kwargs: object) -> AsyncIterator[str]:
        streamed_kwargs.update(kwargs)
        yield "Hola."

    monkeypatch.setattr(llm_streaming, "generate_response_stream", generate_stream)

    local_deltas = [delta async for delta in streaming._text_deltas(http_client, prepared)]

    assert local_deltas == ["Hola."]
    assert streamed_kwargs["history"] == history
    assert streamed_kwargs["active_person"] is active_person

    record = Mock()
    monkeypatch.setattr(streaming, "record_text_turn", record)

    _ = [
        line
        async for line in streaming.stream_pipeline(
            client=http_client,
            prepared=prepared,
            stt_ms=0,
            request_start=time.perf_counter(),
            schedule_proposal=lambda _message, _active_person: None,
        )
    ]

    record_call = record.call_args
    assert record_call is not None
    assert record_call.kwargs["active_person"] is active_person
    assert record_call.kwargs["continuity_turn"] is prepared.continuity


@pytest.mark.integration
@pytest.mark.asyncio
async def test_streaming_schedules_the_proposal_for_a_face_identified_speaker(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming hands the proposal callback the user's words and the actor, never the reply."""
    active_person = _face_active_person()
    prepared = PreparedTextTurn(
        "me gusta el mate", "public-id", [], None, None, active_person, ContinuityTurn((), 7, 0)
    )
    scheduler = Mock()
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(settings, "memory_candidates_enabled", True)

    _ = [
        line
        async for line in streaming.stream_pipeline(
            client=http_client,
            prepared=prepared,
            stt_ms=0,
            request_start=time.perf_counter(),
            schedule_proposal=scheduler,
        )
    ]

    scheduler.assert_called_once_with("me gusta el mate", active_person)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("channel", list(CandidateChannel))
async def test_the_background_bridge_carries_the_clip_the_event_and_the_channel(
    http_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    channel: CandidateChannel,
) -> None:
    """The FastAPI background bridge passes identity as data and keeps the clip in memory."""
    active_person = _face_active_person()
    propose = AsyncMock()
    background_tasks = BackgroundTasks()
    monkeypatch.setattr(transcribe_module, "propose_candidates", propose)
    event = transcribe_module._voice_event_from_transcript("me gusta el mate")

    scheduler = transcribe_module._proposal_scheduler(
        http_client, background_tasks, event=event, wav_bytes=b"canary-clip", channel=channel
    )
    scheduler("me gusta el mate", active_person)
    await background_tasks()

    propose.assert_awaited_once_with(
        http_client,
        "me gusta el mate",
        active_person,
        event=event,
        wav_bytes=b"canary-clip",
        channel=channel,
    )
    assert active_person.role is HouseholdRole.OWNER
