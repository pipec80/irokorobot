"""Unit tests for the bounded P0.3 cognitive controller."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from server.cognition.authorization import (
    AuthorizationRequest,
    ConsentStatus,
    DataSensitivity,
    DataVisibility,
)
from server.cognition.controller import CognitiveController
from server.cognition.household_tools import HouseholdToolName, HouseholdToolResult
from server.cognition.identity import ActivePersonContext, ActivePersonStatus, HouseholdRole
from server.cognition.intent_resolution import IntentMatch, IntentResolution, MemoryAnswer
from server.cognition.models import (
    AuthorizationAction,
    AuthorizationDecision,
    AuthorizationStatus,
    CognitiveEvent,
    Confidence,
    ConfidenceBasis,
    KnowledgeStatus,
)
from server.cognition.response_plan import (
    InformationNeed,
    MemoryAnswerReply,
    ProfileSummaryReply,
    ResponsePlan,
    ResponseSource,
    SceneDescriptionRequest,
    TextTurnPayload,
)
from server.text_turn import TextTurnResult


def _now() -> datetime:
    """A fixed household clock: the controller requires one, only a time question reads it."""
    return datetime(2026, 8, 12, 12, tzinfo=UTC)


def _event(message: str) -> CognitiveEvent[TextTurnPayload]:
    """Build one deterministic chat event for controller tests."""
    occurred_at = datetime(2026, 8, 12, 12, 0, tzinfo=UTC)
    return CognitiveEvent(
        event_id=UUID("11111111-1111-1111-1111-111111111111"),
        schema_version=1,
        event_type="text.turn",
        occurred_at=occurred_at,
        recorded_at=occurred_at,
        source="web.chat",
        correlation_id=UUID("22222222-2222-2222-2222-222222222222"),
        causation_id=None,
        subject_id=None,
        payload=TextTurnPayload(message=message, conversation_id="web-primary"),
    )


def _actor(role: HouseholdRole, person_id: int | None) -> ActivePersonContext:
    """Build one explicit internal actor without deriving identity from text."""
    return ActivePersonContext(
        person_id=person_id,
        display_name="Ada" if person_id is not None else None,
        status=ActivePersonStatus.IDENTIFIED
        if person_id is not None
        else ActivePersonStatus.UNKNOWN,
        confidence=Confidence(
            score=1.0 if person_id is not None else 0.0,
            basis=ConfidenceBasis.ASSERTED
            if person_id is not None
            else ConfidenceBasis.NOT_APPLICABLE,
            calibrated=False,
        ),
        role=role,
        evidence=(),
        resolved_at=datetime(2026, 8, 12, 12, tzinfo=UTC),
    )


def _resolver(actor: ActivePersonContext):
    """Build an async active-person resolver returning a fixed actor."""

    async def _resolve(_event: CognitiveEvent[TextTurnPayload]) -> ActivePersonContext:
        return actor

    return _resolve


def _consent(status: ConsentStatus):
    """Build an async consent resolver returning a fixed status."""

    async def _resolve(
        _event: CognitiveEvent[TextTurnPayload], _actor: ActivePersonContext
    ) -> ConsentStatus:
        return status

    return _resolve


def _decision(request: AuthorizationRequest, status: AuthorizationStatus) -> AuthorizationDecision:
    """Build a request-scoped decision for controller policy fakes."""
    return AuthorizationDecision(
        decision=status,
        action=request.action,
        data_categories=frozenset({"household", "private"}),
        policy_id="test-policy",
        reason="test-safe-reason",
        evaluated_at=request.requested_at,
        correlation_id=request.correlation_id,
    )


@pytest.mark.asyncio
async def test_controller_answers_current_date_without_legacy_delegate() -> None:
    """Reject a date route that sends deterministic knowledge to the LLM path."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Qué fecha es hoy?"))

    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Hoy es miércoles 12 de agosto de 2026."
    assert plan.tool_results[0].value == "2026-08-12"
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_decide_returns_date_plan_without_legacy_delegate() -> None:
    """Expose a deterministic plan without starting generic text generation."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.decide(_event("¿Qué fecha es hoy?"))

    assert isinstance(plan, ResponsePlan)
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Hoy es miércoles 12 de agosto de 2026."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_decide_defers_generic_conversation_without_legacy_delegate() -> None:
    """Allow streaming adapters to retain generic sentence generation."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.decide(_event("Hola, Iroko"))

    assert plan is None
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_calculates_explicit_iso_age_without_legacy_delegate() -> None:
    """Reject an age route that asks the legacy text turn to calculate years."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Qué edad tiene alguien nacido el 2016-10-14?"))

    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.tool_results[0].value == 9
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_denies_private_household_request_before_legacy_delegate() -> None:
    """Reject a protected request that could reach memory or generation first."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED
    assert "información familiar privada" in plan.response
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "¿Cómo se llama mi esposa?",
        "¿Cuándo nació mi hijo?",
        "¿Quién es mi mamá?",
        "¿Qué preferencias tiene mi hija?",
    ],
)
async def test_controller_denies_extended_protected_requests_before_legacy_delegate(
    message: str,
) -> None:
    """Expanded household wording must use the existing protected boundary."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("legacy", "joy", 42, False))
    audit = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        audit_writer=audit,
    )

    plan = await controller.handle(_event(message))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED
    assert "información familiar privada" in plan.response
    audit.assert_awaited_once()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_clarifies_ambiguous_stt_date_without_legacy_delegate() -> None:
    """A known STT corruption must not become an incorrect date or LLM turn."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("legacy", "joy", 42, False))
    audit = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        audit_writer=audit,
    )

    plan = await controller.handle(_event("¿Qué día soy?"))

    assert plan.status is KnowledgeStatus.UNKNOWN
    assert plan.response == (
        "No entendí si preguntas por la fecha actual o por información personal. "
        "¿Podrías reformularlo?"
    )
    audit.assert_not_awaited()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_audits_denial_before_protected_legacy_delegate() -> None:
    """A denied household request is audited before any generation can see it."""
    calls: list[str] = []
    legacy_turn = AsyncMock()
    actor = _actor(HouseholdRole.UNKNOWN, None)

    def policy(request: AuthorizationRequest) -> AuthorizationDecision:
        calls.append("policy")
        assert request.action is AuthorizationAction.READ_HOUSEHOLD_DATA
        assert request.visibility == frozenset({DataVisibility.HOUSEHOLD})
        assert request.sensitivity == frozenset({DataSensitivity.PRIVATE})
        assert request.consent is ConsentStatus.NOT_REQUIRED
        return _decision(request, AuthorizationStatus.DENIED)

    async def audit(request: AuthorizationRequest, decision: AuthorizationDecision) -> None:
        calls.append("audit")
        assert decision.decision is AuthorizationStatus.DENIED
        assert request.actor is actor

    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(actor),
        policy_evaluator=policy,
        audit_writer=audit,
    )

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED
    assert calls == ["policy", "audit"]
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_keeps_allowed_household_request_unknown_until_v4_cutover() -> None:
    """Policy permission alone must not fabricate an unconnected v4 result."""
    legacy_turn = AsyncMock()
    actor = _actor(HouseholdRole.OWNER, 7)
    audit = AsyncMock()
    policy = Mock(side_effect=lambda request: _decision(request, AuthorizationStatus.ALLOWED))
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(actor),
        policy_evaluator=policy,
        audit_writer=audit,
    )

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    assert plan.status is KnowledgeStatus.UNKNOWN
    assert "todavía" in plan.response
    audit.assert_awaited_once()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_dispatches_trusted_child_names_without_legacy_delegate() -> None:
    """Use only the injected family tool for the narrow self-child name pattern."""
    legacy_turn = AsyncMock()
    actor = _actor(HouseholdRole.OWNER, 7)
    tools = Mock()
    tools.get_children = AsyncMock(
        return_value=HouseholdToolResult(
            tool_name=HouseholdToolName.GET_CHILDREN,
            status=KnowledgeStatus.KNOWN,
            value=("Joaquín", "Paula"),
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(actor),
        household_tools=tools,
        consent_resolver=_consent(ConsentStatus.GRANTED),
    )

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Tus hijos son Joaquín y Paula."
    assert plan.tool_results[0].tool_name == "get_children"
    tools.get_children.assert_awaited_once()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_dispatches_trusted_child_count_without_legacy_delegate() -> None:
    """Count children through the injected deterministic tool only."""
    legacy_turn = AsyncMock()
    actor = _actor(HouseholdRole.OWNER, 7)
    tools = Mock()
    tools.count_children = AsyncMock(
        return_value=HouseholdToolResult(
            tool_name=HouseholdToolName.COUNT_CHILDREN,
            status=KnowledgeStatus.KNOWN,
            value=2,
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(actor),
        household_tools=tools,
        consent_resolver=_consent(ConsentStatus.GRANTED),
    )

    plan = await controller.handle(_event("¿Cuántos hijos tengo?"))

    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Tienes 2 hijos."
    assert plan.tool_results[0].tool_name == "count_children"
    tools.count_children.assert_awaited_once()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_denies_personal_relationship_request_before_legacy_delegate() -> None:
    """A personal relationship request must not enter legacy generation."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Quién es mi padre?"))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_delegates_generic_conversation_with_original_inputs() -> None:
    """Preserve the existing local text path for safe generic conversation."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("Hola", "joy", 42, False))
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("Hola, Iroko"))

    assert plan.response == "Hola"
    assert plan.emotion == "joy"
    assert plan.duration_ms == 42
    legacy_turn.assert_awaited_once_with("Hola, Iroko", "web-primary")


@pytest.mark.asyncio
async def test_controller_dispatches_the_north_star_children_phrasing() -> None:
    """The exact Plan 0026 acceptance phrasing must reach the deterministic tool."""
    legacy_turn = AsyncMock()
    actor = _actor(HouseholdRole.OWNER, 7)
    tools = Mock()
    tools.get_children = AsyncMock(
        return_value=HouseholdToolResult(
            tool_name=HouseholdToolName.GET_CHILDREN,
            status=KnowledgeStatus.KNOWN,
            value=("Joaquín", "Martina"),
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(actor),
        household_tools=tools,
        consent_resolver=_consent(ConsentStatus.GRANTED),
    )

    plan = await controller.handle(_event("¿Quiénes son mis hijos?"))

    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Tus hijos son Joaquín y Martina."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_identity_and_consent_resolve_only_for_protected_branches() -> None:
    """Generic and date requests must never await actor or consent resolution."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("Hola", "joy", 42, False))
    actor = _actor(HouseholdRole.OWNER, 7)
    resolver = AsyncMock(return_value=actor)
    consent = AsyncMock(return_value=ConsentStatus.GRANTED)
    tools = Mock()
    tools.get_children = AsyncMock(
        return_value=HouseholdToolResult(
            tool_name=HouseholdToolName.GET_CHILDREN,
            status=KnowledgeStatus.KNOWN,
            value=("Joaquín", "Martina"),
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=resolver,
        household_tools=tools,
        consent_resolver=consent,
    )

    await controller.handle(_event("Hola, Iroko"))
    resolver.assert_not_awaited()
    consent.assert_not_awaited()

    await controller.handle(_event("¿Qué fecha es hoy?"))
    resolver.assert_not_awaited()
    consent.assert_not_awaited()

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))
    resolver.assert_awaited_once()
    consent.assert_awaited_once()
    assert plan.status is KnowledgeStatus.KNOWN


@pytest.mark.asyncio
async def test_unknown_actor_never_reaches_the_household_tool() -> None:
    """An unresolved actor must fall back to the protected denial, not the tool."""
    legacy_turn = AsyncMock()
    unknown = _actor(HouseholdRole.UNKNOWN, None)
    tools = Mock()
    tools.get_children = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=_resolver(unknown),
        household_tools=tools,
    )

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED
    tools.get_children.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_consumes_the_injected_resolver_instead_of_classifying() -> None:
    """C5: the controller must use the injected resolver, not an inline classifier."""
    legacy_turn = AsyncMock()
    resolver = Mock(
        return_value=IntentResolution(
            need=InformationNeed.CURRENT_DATE, match=IntentMatch.EXACT, rule_id="test.date"
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn, intent_resolver=resolver
    )

    plan = await controller.handle(_event("cualquier texto de prueba"))

    resolver.assert_called_once_with("cualquier texto de prueba")
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Hoy es miércoles 12 de agosto de 2026."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_defers_to_legacy_when_resolver_returns_generic() -> None:
    """A resolver returning GENERIC_CONVERSATION must leave decide() returning None."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("Hola", "joy", 42, False))
    resolver = Mock(
        return_value=IntentResolution(
            need=InformationNeed.GENERIC_CONVERSATION, match=IntentMatch.NONE, rule_id=None
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn, intent_resolver=resolver
    )

    decided = await controller.decide(_event("cualquier texto"))
    assert decided is None

    plan = await controller.handle(_event("cualquier texto"))
    assert plan.response == "Hola"
    legacy_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_controller_rejects_non_iso_age_without_legacy_delegate() -> None:
    """A non-ISO age request stays a safe deterministic unknown, never generic LLM."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Qué edad tengo?"))

    assert plan.status is KnowledgeStatus.UNKNOWN
    assert plan.response == "No puedo calcular la edad sin una fecha de nacimiento ISO válida."
    legacy_turn.assert_not_awaited()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unclear_need_gets_the_fixed_phrase_never_generation() -> None:
    """Plan 0069: the routes answer unclear speech first; the controller covers it anyway."""
    legacy_turn = AsyncMock()
    resolver = Mock(
        return_value=IntentResolution(
            need=InformationNeed.UNCLEAR_SPEECH, match=IntentMatch.EXACT, rule_id="test.unclear"
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn, intent_resolver=resolver
    )

    plan = await controller.handle(_event("cualquier texto de prueba"))

    assert plan.response == "No te entendí bien. ¿Me lo repites?"
    assert plan.need is InformationNeed.UNCLEAR_SPEECH
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_decide_returns_scene_capability_without_legacy_or_policy() -> None:
    """C7: a scene request is a capability, never a closed plan or legacy delegate."""
    legacy_turn = AsyncMock()
    policy_evaluator = Mock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        policy_evaluator=policy_evaluator,
    )

    decision = await controller.decide(_event("¿Qué ves?"))

    assert decision == SceneDescriptionRequest()
    legacy_turn.assert_not_awaited()
    policy_evaluator.assert_not_called()


@pytest.mark.asyncio
async def test_controller_handle_raises_for_scene_capability_instead_of_delegating() -> None:
    """`handle()` must never leak a scene capability into legacy text generation."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    with pytest.raises(RuntimeError):
        await controller.handle(_event("¿Qué ves?"))

    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_biometric_enrollment_returns_fixed_denial_without_camera_or_legacy() -> (
    None
):
    """Any unequivocal enrollment cue is rejected without camera, model, or legacy text."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("Aprende mi cara, soy PersonaDePrueba"))

    assert isinstance(plan, ResponsePlan)
    assert plan.status is KnowledgeStatus.UNKNOWN
    assert (
        plan.response
        == "Todavía no puedo registrar rostros: hace falta administración local y consentimiento."
    )
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_active_identity_greets_the_authenticated_owner() -> None:
    """ACTIVE_IDENTITY names the observed owner and never spends a grant (ADR-0015)."""
    legacy_turn = AsyncMock()
    owner = _actor(HouseholdRole.OWNER, person_id=1)
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=_resolver(owner),
    )

    plan = await controller.handle(_event("¿Quién soy?"))

    assert isinstance(plan, ResponsePlan)
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Eres Ada."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_controller_active_identity_denies_without_fresh_evidence() -> None:
    """Without a fresh owner grant, ACTIVE_IDENTITY stays the fixed unknown copy."""
    legacy_turn = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("¿Quién soy?"))

    assert isinstance(plan, ResponsePlan)
    assert plan.status is KnowledgeStatus.UNKNOWN
    assert plan.response == "Todavía no puedo confirmar quién eres."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_who_am_i_never_awaits_the_resolver_that_spends_the_grant() -> None:
    """The answer comes from the observed actor; the consuming resolver stays untouched."""
    owner = _actor(HouseholdRole.OWNER, person_id=1)
    spending = AsyncMock(return_value=owner)
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=AsyncMock(),
        active_person_resolver=spending,
        observed_person_resolver=_resolver(owner),
    )

    plan = await controller.handle(_event("¿Quién soy?"))

    assert plan.response == "Eres Ada."
    spending.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_household_question_that_reads_nothing_never_spends_the_grant() -> None:
    """The "not connected yet" answer reads no data, so it must not burn the owner's grant."""
    owner = _actor(HouseholdRole.OWNER, person_id=7)
    spending = AsyncMock(return_value=owner)
    audit = AsyncMock()
    seen: list[ActivePersonContext] = []

    def policy(request: AuthorizationRequest) -> AuthorizationDecision:
        seen.append(request.actor)
        return _decision(request, AuthorizationStatus.ALLOWED)

    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=AsyncMock(),
        active_person_resolver=spending,
        observed_person_resolver=_resolver(owner),
        policy_evaluator=policy,
        audit_writer=audit,
    )

    plan = await controller.handle(_event("¿Cómo se llama mi esposa?"))

    assert plan.status is KnowledgeStatus.UNKNOWN
    assert "todavía" in plan.response
    spending.assert_not_awaited()
    assert seen == [owner]  # the policy still judged the observed actor
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_observed_stranger_is_denied_a_household_question() -> None:
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=AsyncMock(),
        observed_person_resolver=_resolver(_actor(HouseholdRole.UNKNOWN, None)),
    )

    plan = await controller.handle(_event("¿Cómo se llama mi esposa?"))

    assert plan.status is KnowledgeStatus.UNAUTHORIZED


@pytest.mark.asyncio
async def test_the_children_read_is_the_only_branch_that_spends_the_grant() -> None:
    """Only the branch that reads authorized data awaits the consuming resolver."""
    owner = _actor(HouseholdRole.OWNER, person_id=7)
    spending = AsyncMock(return_value=owner)
    observed = AsyncMock(return_value=owner)
    tools = Mock()
    tools.get_children = AsyncMock(
        return_value=HouseholdToolResult(
            tool_name=HouseholdToolName.GET_CHILDREN,
            status=KnowledgeStatus.KNOWN,
            value=("Joaquín",),
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=AsyncMock(),
        active_person_resolver=spending,
        observed_person_resolver=observed,
        household_tools=tools,
        consent_resolver=AsyncMock(return_value=ConsentStatus.GRANTED),
    )

    await controller.handle(_event("¿Quién soy?"))
    await controller.handle(_event("¿Cómo se llama mi esposa?"))
    spending.assert_not_awaited()

    plan = await controller.handle(_event("¿Cómo se llaman mis hijos?"))

    spending.assert_awaited_once()
    assert plan.status is KnowledgeStatus.KNOWN


# --- the answer to a memory offer (Plan 0063, ADR 0021 decision 9) ----------------------------


def _legacy(response: str = "Respuesta normal.") -> AsyncMock:
    return AsyncMock(
        return_value=TextTurnResult(
            response=response, emotion="neutral", duration_ms=5, llm_failed=False
        )
    )


@pytest.mark.asyncio
async def test_an_answer_resolves_the_actor_first_and_speaks_the_fixed_result() -> None:
    """The actor is resolved (face and voice) before the answerer reads anything."""
    order: list[str] = []
    actor = _actor(HouseholdRole.OWNER, 7)

    async def observe(_event: CognitiveEvent[TextTurnPayload]) -> ActivePersonContext:
        order.append("actor")
        return actor

    async def answer(
        parsed: MemoryAnswer, who: ActivePersonContext, event: CognitiveEvent[TextTurnPayload]
    ) -> MemoryAnswerReply | None:
        order.append("answer")
        assert parsed == MemoryAnswer(accept=True, phrase="el mate")
        assert who is actor
        assert event.correlation_id == UUID("22222222-2222-2222-2222-222222222222")
        return MemoryAnswerReply("Listo, lo guardé.")

    legacy_turn = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
        memory_answerer=answer,
    )

    plan = await controller.handle(_event("Sí, autorizo guardar el mate"))

    assert order == ["actor", "answer"]
    assert plan.need is InformationNeed.MEMORY_ANSWER
    assert plan.response == "Listo, lo guardé."
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, expected",
    [
        ("Sí, autorizo.", MemoryAnswer(accept=True, phrase="")),
        ("No autorizo.", MemoryAnswer(accept=False, phrase="")),
    ],
)
async def test_a_verb_alone_resolves_the_actor_first_and_reaches_the_answerer(
    message: str, expected: MemoryAnswer
) -> None:
    """The short answer is the same shape as the long one: the actor first, then the answerer."""
    order: list[str] = []
    actor = _actor(HouseholdRole.OWNER, 7)

    async def observe(_event: CognitiveEvent[TextTurnPayload]) -> ActivePersonContext:
        order.append("actor")
        return actor

    async def answer(
        parsed: MemoryAnswer, who: ActivePersonContext, _event: CognitiveEvent[TextTurnPayload]
    ) -> MemoryAnswerReply | None:
        order.append("answer")
        assert parsed == expected
        assert who is actor
        return MemoryAnswerReply("Listo, lo guardé.")

    legacy_turn = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
        memory_answerer=answer,
    )

    plan = await controller.handle(_event(message))

    assert order == ["actor", "answer"]
    assert plan.need is InformationNeed.MEMORY_ANSWER
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_answer_nobody_can_use_falls_through_to_the_ordinary_turn() -> None:
    """No offer, a weaker actor or a refusal: the reply is exactly the generic one."""
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    answer = AsyncMock(return_value=None)
    legacy_turn = _legacy("Claro, el mate es rico.")
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
        memory_answerer=answer,
    )

    event = _event("Sí, autorizo guardar el mate")
    assert await controller.decide(event) is None
    plan = await controller.handle(event)

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    assert plan.response == "Claro, el mate es rico."
    legacy_turn.assert_awaited_once()
    # The classic route runs decide() then handle(): the answer is tried once per event.
    observe.assert_awaited_once()
    answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_channel_without_the_answerer_never_resolves_the_actor_for_an_answer() -> None:
    """/chat and /vision/respond inject no answerer: the shape falls through untouched."""
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    legacy_turn = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
    )

    assert await controller.decide(_event("Sí, autorizo guardar el mate")) is None
    observe.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_answer_branch_never_spends_a_grant() -> None:
    """The answer uses the observing resolver; the spending one is never awaited."""
    spend = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=_legacy(),
        active_person_resolver=spend,
        observed_person_resolver=observe,
        memory_answerer=AsyncMock(return_value=MemoryAnswerReply("Está bien, no lo guardo.")),
    )

    plan = await controller.decide(_event("No autorizo guardar el mate"))

    assert isinstance(plan, ResponsePlan)
    assert plan.response == "Está bien, no lo guardo."
    spend.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_generic_plan_carries_the_offer_apart_from_the_response() -> None:
    """The offer is spoken after the reply; it is never part of the reply's text."""
    legacy_turn = AsyncMock(
        return_value=TextTurnResult(
            response="Hola.",
            emotion="neutral",
            duration_ms=5,
            llm_failed=False,
            offer="Antes me dijiste que te gusta el mate.",
        )
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12), now=_now, legacy_turn=legacy_turn
    )

    plan = await controller.handle(_event("hola"))

    assert plan.response == "Hola."
    assert plan.offer == "Antes me dijiste que te gusta el mate."


def test_an_empty_offer_is_refused_by_the_plan() -> None:
    with pytest.raises(ValueError, match="offer"):
        ResponsePlan(
            need=InformationNeed.GENERIC_CONVERSATION,
            status=KnowledgeStatus.UNKNOWN,
            source=ResponseSource.LEGACY_TEXT_TURN,
            response="Hola.",
            offer="",
        )


@pytest.mark.asyncio
async def test_a_repeated_decide_of_the_same_event_answers_the_offer_once() -> None:
    """D-13: the plan is cached by event id, so decide() then handle() cannot answer twice."""
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    answer = AsyncMock(return_value=MemoryAnswerReply("Listo, lo guardé."))
    legacy_turn = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
        memory_answerer=answer,
    )
    event = _event("Sí, autorizo guardar el mate")

    first = await controller.decide(event)
    second = await controller.decide(event)
    handled = await controller.handle(event)

    assert isinstance(first, ResponsePlan)
    assert second is first
    assert handled is first
    answer.assert_awaited_once()
    observe.assert_awaited_once()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_events_with_the_same_message_are_each_answered() -> None:
    """The cache key is the event id, never the message: a second event is a second answer."""
    answer = AsyncMock(
        side_effect=[
            MemoryAnswerReply("Listo, lo guardé."),
            MemoryAnswerReply("Está bien, no lo guardo."),
        ]
    )
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=_legacy(),
        observed_person_resolver=AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7)),
        memory_answerer=answer,
    )
    first_event = _event("Sí, autorizo guardar el mate")
    second_event = first_event.model_copy(
        update={"event_id": UUID("33333333-3333-3333-3333-333333333333")}
    )

    first = await controller.decide(first_event)
    second = await controller.decide(second_event)

    assert isinstance(first, ResponsePlan)
    assert isinstance(second, ResponsePlan)
    assert first.response == "Listo, lo guardé."
    assert second.response == "Está bien, no lo guardo."
    assert answer.await_count == 2


# --- the retry: only the voice failed (Plan 0068, D-3 and D-4) ---------------------------------


@pytest.mark.asyncio
async def test_a_retry_reply_becomes_a_deterministic_plan_that_expects_a_short_reply() -> None:
    """The typed reply carries the hint into the plan; the actor is still resolved first."""
    order: list[str] = []
    actor = _actor(HouseholdRole.OWNER, 7)

    async def observe(_event: CognitiveEvent[TextTurnPayload]) -> ActivePersonContext:
        order.append("actor")
        return actor

    async def answer(
        _parsed: MemoryAnswer, who: ActivePersonContext, _event: CognitiveEvent[TextTurnPayload]
    ) -> MemoryAnswerReply | None:
        order.append("answer")
        assert who is actor
        return MemoryAnswerReply("Dímelo un poco más largo.", expects_short_reply=True)

    legacy_turn = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observe,
        memory_answerer=answer,
    )

    plan = await controller.handle(_event("Sí, autorizo."))

    assert order == ["actor", "answer"]
    assert plan.need is InformationNeed.MEMORY_ANSWER
    assert plan.source is ResponseSource.DETERMINISTIC
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.response == "Dímelo un poco más largo."
    assert plan.expects_short_reply is True
    assert plan.offer is None
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_plain_reply_leaves_the_plan_without_the_hint() -> None:
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=_legacy(),
        observed_person_resolver=AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7)),
        memory_answerer=AsyncMock(return_value=MemoryAnswerReply("Listo, lo guardé.")),
    )

    plan = await controller.handle(_event("Sí, autorizo."))

    assert plan.expects_short_reply is False


@pytest.mark.asyncio
async def test_the_retry_is_cached_per_event_like_any_answer() -> None:
    """decide() then handle() on the classic route must not ask the answerer twice."""
    answer = AsyncMock(return_value=MemoryAnswerReply("Otra vez.", expects_short_reply=True))
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=_legacy(),
        observed_person_resolver=observe,
        memory_answerer=answer,
    )
    event = _event("Sí, autorizo.")

    first = await controller.decide(event)
    handled = await controller.handle(event)

    assert isinstance(first, ResponsePlan)
    assert handled is first
    assert first.expects_short_reply is True
    answer.assert_awaited_once()
    observe.assert_awaited_once()


def test_a_plan_expects_no_short_reply_unless_told() -> None:
    plan = ResponsePlan(
        need=InformationNeed.CURRENT_DATE,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response="Hoy es 2026-08-12.",
    )

    assert plan.expects_short_reply is False


def test_the_typed_reply_is_frozen_and_defaults_to_no_hint() -> None:
    reply = MemoryAnswerReply("Hola.")

    assert reply.expects_short_reply is False
    with pytest.raises(AttributeError):
        reply.phrase = "otra"  # type: ignore[misc]  # mutation is what this test refutes


# --- the explicit question «¿qué sabes de mí?» (Plan 0074, ADR 0026 decision 5) ---------------

_SUMMARY = "Esto es lo que sé de ti. Me has dicho que te gusta: el mate."
_SUMMARY_UNKNOWN = "Todavía no puedo confirmar quién eres para contarte lo que sé de ti."
_SUMMARY_UNAVAILABLE = "Ahora no puedo revisar lo que sé de ti. Inténtalo de nuevo en un rato."
_SUMMARY_QUESTION = "¿Qué sabes de mí?"


def _summary_controller(
    *,
    summarizer: AsyncMock | None,
    actor: ActivePersonContext,
    legacy_turn: AsyncMock | None = None,
    active_person_resolver: AsyncMock | None = None,
) -> CognitiveController:
    extra = (
        {} if active_person_resolver is None else {"active_person_resolver": active_person_resolver}
    )
    return CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn or _legacy(),
        observed_person_resolver=_resolver(actor),
        profile_summarizer=summarizer,
        **extra,
    )


@pytest.mark.asyncio
async def test_profile_summary_speaks_the_summarizer_text_and_never_the_model() -> None:
    legacy_turn = _legacy()
    owner = _actor(HouseholdRole.OWNER, 7)
    summarizer = AsyncMock(return_value=ProfileSummaryReply(text=_SUMMARY))
    controller = _summary_controller(summarizer=summarizer, actor=owner, legacy_turn=legacy_turn)

    event = _event(_SUMMARY_QUESTION)
    plan = await controller.handle(event)

    assert plan.need is InformationNeed.PROFILE_SUMMARY
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.source is ResponseSource.DETERMINISTIC
    assert plan.response == _SUMMARY
    summarizer.assert_awaited_once_with(owner, event)
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unidentified_speaker_gets_the_fixed_phrase_and_the_summarizer_is_not_awaited() -> (
    None
):
    summarizer = AsyncMock(return_value=ProfileSummaryReply(text=_SUMMARY))
    controller = _summary_controller(
        summarizer=summarizer, actor=_actor(HouseholdRole.UNKNOWN, None)
    )

    plan = await controller.handle(_event(_SUMMARY_QUESTION))

    assert plan.need is InformationNeed.PROFILE_SUMMARY
    assert plan.status is KnowledgeStatus.UNKNOWN
    assert plan.response == _SUMMARY_UNKNOWN
    summarizer.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_denied_reply_gets_the_same_phrase_as_a_stranger() -> None:
    """No oracle: an identified non-owner cannot be told apart from an unknown speaker."""
    denied = AsyncMock(return_value=ProfileSummaryReply(text=None, denied=True))
    non_owner = _summary_controller(summarizer=denied, actor=_actor(HouseholdRole.ADULT, 8))
    stranger = _summary_controller(
        summarizer=AsyncMock(), actor=_actor(HouseholdRole.UNKNOWN, None)
    )

    from_non_owner = await non_owner.handle(_event(_SUMMARY_QUESTION))
    from_stranger = await stranger.handle(_event(_SUMMARY_QUESTION))

    assert from_non_owner == from_stranger
    assert from_non_owner.response == _SUMMARY_UNKNOWN
    denied.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_read_gets_the_unavailable_phrase() -> None:
    summarizer = AsyncMock(return_value=ProfileSummaryReply(text=None))
    controller = _summary_controller(summarizer=summarizer, actor=_actor(HouseholdRole.OWNER, 7))

    plan = await controller.handle(_event(_SUMMARY_QUESTION))

    assert plan.need is InformationNeed.PROFILE_SUMMARY
    assert plan.status is KnowledgeStatus.UNKNOWN
    assert plan.response == _SUMMARY_UNAVAILABLE


@pytest.mark.asyncio
async def test_a_channel_without_the_summarizer_falls_through() -> None:
    observe = AsyncMock(return_value=_actor(HouseholdRole.OWNER, 7))
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=_legacy(),
        observed_person_resolver=observe,
    )

    assert await controller.decide(_event(_SUMMARY_QUESTION)) is None
    observe.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_summary_never_spends_a_grant() -> None:
    owner = _actor(HouseholdRole.OWNER, 7)
    spending = AsyncMock(return_value=owner)
    controller = _summary_controller(
        summarizer=AsyncMock(return_value=ProfileSummaryReply(text=_SUMMARY)),
        actor=owner,
        active_person_resolver=spending,
    )

    await controller.handle(_event(_SUMMARY_QUESTION))

    spending.assert_not_awaited()


def test_a_profile_summary_reply_never_shows_its_text_in_the_repr() -> None:
    assert "quokka" not in repr(ProfileSummaryReply(text="Te gusta el quokka."))


_NAMED_QUESTION = "¿Cuándo nació Zeta?"


def _named_controller(
    actor: ActivePersonContext, *, names: frozenset[str] = frozenset({"Zeta"})
) -> tuple[CognitiveController, AsyncMock, AsyncMock, AsyncMock, AsyncMock]:
    """Build a controller with the name seam; returns it with its four spies."""
    legacy_turn = AsyncMock(return_value=TextTurnResult("legacy", "joy", 42, False))
    observed = AsyncMock(return_value=actor)
    spending = AsyncMock(return_value=actor)
    reader = AsyncMock(return_value=names)
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        active_person_resolver=spending,
        observed_person_resolver=observed,
        household_names=reader,
    )
    return controller, legacy_turn, observed, spending, reader


@pytest.mark.asyncio
async def test_an_identified_person_asking_about_a_stored_name_takes_the_protected_path() -> None:
    controller, legacy_turn, _, spending, _ = _named_controller(_actor(HouseholdRole.OWNER, 7))

    plan = await controller.handle(_event(_NAMED_QUESTION))

    assert plan.need is InformationNeed.PROTECTED_HOUSEHOLD
    legacy_turn.assert_not_awaited()
    spending.assert_not_awaited()  # observed only: no grant is spent


@pytest.mark.asyncio
async def test_a_name_the_household_does_not_know_stays_conversation() -> None:
    controller, legacy_turn, *_ = _named_controller(_actor(HouseholdRole.OWNER, 7))

    plan = await controller.handle(_event("¿Cuándo nació Mozart?"))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    legacy_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_visitor_asking_about_a_stored_name_stays_conversation() -> None:
    """The reply is the model's, which holds no household data: it cannot reveal the name."""
    controller, legacy_turn, observed, _, _ = _named_controller(_actor(HouseholdRole.UNKNOWN, None))

    plan = await controller.handle(_event(_NAMED_QUESTION))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    legacy_turn.assert_awaited_once()
    observed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [HouseholdRole.CHILD, HouseholdRole.UNKNOWN])
async def test_an_identified_person_the_policy_refuses_cannot_confirm_a_stored_name(
    role: HouseholdRole,
) -> None:
    """A refusal here would tell a stored name from any other: the reply stays the model's."""
    controller, legacy_turn, *_ = _named_controller(_actor(role, 9))

    plan = await controller.handle(_event(_NAMED_QUESTION))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    legacy_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_question_without_a_stored_name_never_judges_the_face_or_the_voice() -> None:
    """«¿Sabes…?» and «¿Quién es…?» are everyday turns: they cost one read, not seconds."""
    controller, _, observed, _, reader = _named_controller(_actor(HouseholdRole.OWNER, 7))

    await controller.handle(_event("¿Quién es el presidente de Chile?"))

    reader.assert_awaited_once()
    observed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_story_with_a_name_reads_nothing() -> None:
    controller, legacy_turn, observed, _, reader = _named_controller(_actor(HouseholdRole.OWNER, 7))

    await controller.handle(_event("Zeta llegó tarde."))

    legacy_turn.assert_awaited_once()
    observed.assert_not_awaited()
    reader.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_classic_route_reads_the_names_once_per_event() -> None:
    """The classic route calls decide() and then handle() with the same event."""
    controller, _, _, _, reader = _named_controller(
        _actor(HouseholdRole.OWNER, 7), names=frozenset({"Otro"})
    )
    event = _event(_NAMED_QUESTION)

    assert await controller.decide(event) is None
    await controller.handle(event)

    reader.assert_awaited_once()


@pytest.mark.asyncio
async def test_without_the_seam_a_named_question_is_conversation_and_observes_nobody() -> None:
    legacy_turn = AsyncMock(return_value=TextTurnResult("legacy", "joy", 42, False))
    observed = AsyncMock()
    controller = CognitiveController(
        today=lambda: date(2026, 8, 12),
        now=_now,
        legacy_turn=legacy_turn,
        observed_person_resolver=observed,
    )

    plan = await controller.handle(_event(_NAMED_QUESTION))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    observed.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_store_answer_leaves_the_turn_as_conversation() -> None:
    controller, legacy_turn, *_ = _named_controller(
        _actor(HouseholdRole.OWNER, 7), names=frozenset()
    )

    plan = await controller.handle(_event(_NAMED_QUESTION))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    legacy_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stored_common_word_gives_the_fixed_reply_to_an_identified_person() -> None:
    """A stated limit: a pet called Luna and an everyday question about the moon."""
    controller, legacy_turn, *_ = _named_controller(
        _actor(HouseholdRole.OWNER, 7), names=frozenset({"Luna"})
    )

    plan = await controller.handle(_event("¿Qué sabes de la luna?"))

    assert plan.need is InformationNeed.PROTECTED_HOUSEHOLD
    legacy_turn.assert_not_awaited()


def _clock_controller(**collaborators: object) -> tuple[CognitiveController, Mock]:
    """Build a controller whose clock reads 13:31 in the household, counting the reads."""
    now = Mock(return_value=datetime.fromisoformat("2026-12-24T13:31:00-03:00"))
    collaborators.setdefault("legacy_turn", AsyncMock())
    controller = CognitiveController(
        today=lambda: date(2026, 12, 24),
        now=now,
        **collaborators,  # type: ignore[arg-type]  # each test passes real collaborator names
    )
    return controller, now


@pytest.mark.asyncio
async def test_the_model_is_not_called_for_the_time() -> None:
    legacy_turn = AsyncMock()
    controller, now = _clock_controller(legacy_turn=legacy_turn)

    plan = await controller.handle(_event("¿Qué hora es?"))

    assert plan.need is InformationNeed.CURRENT_TIME
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.source is ResponseSource.DETERMINISTIC
    assert plan.response == "Es la una y treinta y uno de la tarde."
    assert plan.tool_results[0].value == "13:31"
    now.assert_called_once_with()
    legacy_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stranger_may_ask_the_time() -> None:
    """The time is nobody's data: no face or voice is judged, nothing is audited or read."""
    resolver, observer, audit, paper = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    paper.return_value = None
    controller, _now = _clock_controller(
        active_person_resolver=resolver,
        observed_person_resolver=observer,
        audit_writer=audit,
        paper_answerer=paper,
        secret_guard=True,
    )

    plan = await controller.decide(_event("Iroko, ¿qué hora es?"))

    assert isinstance(plan, ResponsePlan)
    assert plan.response == "Es la una y treinta y uno de la tarde."
    for collaborator in (resolver, observer, audit, paper):
        collaborator.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_date_is_spoken_in_words() -> None:
    controller, _now = _clock_controller()

    plan = await controller.handle(_event("¿Qué día es hoy?"))

    assert plan.response == "Hoy es jueves 24 de diciembre de 2026."
    assert plan.tool_results[0].value == "2026-12-24"


def test_the_clock_is_required() -> None:
    """A default would hand a composition a zone nobody chose."""
    with pytest.raises(TypeError, match="now"):
        CognitiveController(today=lambda: date(2026, 8, 12), legacy_turn=AsyncMock())  # type: ignore[call-arg]  # the point
