"""The document branch of the controller (Plan 0088 Task B8, D-11, D-14, D-15)."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, create_autospec

import pytest
from server.cognition.controller import CognitiveController
from server.cognition.document_cues import DocumentCue
from server.cognition.identity import ActivePersonContext, HouseholdRole
from server.cognition.intent_resolution import resolve_information_need
from server.cognition.models import KnowledgeStatus
from server.cognition.recall_cues import CueStrength
from server.cognition.response_plan import (
    DOCUMENT_RESERVED,
    DocumentReply,
    InformationNeed,
    RecallReply,
)

from tests.unit.test_controller_recall import _actor, _event, _legacy, _now

pytestmark = pytest.mark.unit

_STRONG = "¿Qué dice mi manual de la lavadora sobre el filtro?"
_WEAK = "¿Qué dice el manual de la lavadora sobre el filtro?"
_RECALL = "¿Qué te conté del cerro?"
_ANSWER = "Según Manual de la lavadora: gírelo hacia la izquierda."
_NOT_FOUND = "No lo encuentro en tus documentos."
_REFUSAL = "Todavía no puedo confirmar quién eres para contarte lo que sé de ti."


def _controller(
    documents: AsyncMock | None,
    actor: ActivePersonContext,
    *,
    recall: AsyncMock | None = None,
    legacy: AsyncMock | None = None,
    finder: AsyncMock | None = None,
    names: AsyncMock | None = None,
    resolver: object = resolve_information_need,
) -> CognitiveController:
    async def observe(_event: object) -> ActivePersonContext:
        return actor

    return CognitiveController(
        today=lambda: date(2026, 11, 4),
        now=_now,
        legacy_turn=legacy or _legacy(),
        observed_person_resolver=observe,
        active_person_resolver=AsyncMock(return_value=actor),
        recall_answerer=recall,
        document_answerer=documents,
        held_title_finder=finder,
        household_names=names,
        intent_resolver=resolver,  # type: ignore[arg-type]  # a recording wrapper, same call shape
    )


def _reply(**values: object) -> AsyncMock:
    return AsyncMock(return_value=DocumentReply(**values))  # type: ignore[arg-type]  # test values


async def test_a_found_answer_is_spoken_as_a_document_plan() -> None:
    legacy = _legacy()
    answerer = _reply(text=_ANSWER, found=True)

    plan = await _controller(answerer, _actor(7), legacy=legacy).handle(_event(_WEAK))

    assert (plan.need, plan.status, plan.response) == (
        InformationNeed.DOCUMENT,
        KnowledgeStatus.KNOWN,
        _ANSWER,
    )
    legacy.assert_not_awaited()
    assert answerer.await_args is not None
    _, cue, _ = answerer.await_args.args
    assert cue.strength is CueStrength.WEAK


async def test_a_strong_cue_with_nothing_found_says_the_fixed_phrase() -> None:
    plan = await _controller(_reply(text=None), _actor(7)).handle(_event(_STRONG))

    assert plan.response == _NOT_FOUND


async def test_a_weak_cue_naming_no_held_document_converses() -> None:
    legacy = _legacy()

    plan = await _controller(_reply(text=None, scope_found=False), _actor(7), legacy=legacy).handle(
        _event(_WEAK)
    )

    assert plan.response == "Respuesta normal."
    legacy.assert_awaited_once()


async def test_a_weak_cue_naming_a_held_document_with_nothing_found_says_the_fixed_phrase() -> None:
    """Plan 0092 Task 18 (hardware), ADR 0043 decision 5: the owner holds the named document, so
    the model never speaks for it; with no sentence found the fixed phrase answers."""
    legacy = _legacy()

    plan = await _controller(_reply(text=None), _actor(7), legacy=legacy).handle(_event(_WEAK))

    assert plan.response == _NOT_FOUND
    legacy.assert_not_awaited()


async def test_a_failure_text_is_spoken_even_for_a_weak_cue() -> None:
    plan = await _controller(_reply(text=_NOT_FOUND), _actor(7)).handle(_event(_WEAK))

    assert plan.response == _NOT_FOUND


@pytest.mark.parametrize(
    "actor", [_actor(None), _actor(9, role=HouseholdRole.GUEST)], ids=["no face", "visitor"]
)
async def test_a_stranger_hears_the_generic_denial_on_a_strong_cue(
    actor: ActivePersonContext,
) -> None:
    answerer = _reply(text=None, denied=True)

    plan = await _controller(answerer, actor).handle(_event(_STRONG))

    assert plan.response == _REFUSAL


async def test_no_face_is_never_handed_to_the_answerer() -> None:
    answerer = _reply(text=_ANSWER, found=True)

    await _controller(answerer, _actor(None)).handle(_event(_STRONG))

    answerer.assert_not_awaited()


async def test_a_recall_cue_never_reads_documents_and_a_document_cue_never_reads_the_diary() -> (
    None
):
    documents = _reply(text=_ANSWER, found=True)
    recall = AsyncMock(return_value=RecallReply(text="Me contaste algo.", found=True))
    controller = _controller(documents, _actor(7), recall=recall)

    await controller.handle(_event(_RECALL, event_id=1))
    documents.assert_not_awaited()
    await controller.handle(_event(_WEAK, event_id=2))
    assert recall.await_count == 1


async def test_without_the_answerer_a_document_question_is_conversation() -> None:
    legacy = _legacy()

    plan = await _controller(None, _actor(7), legacy=legacy).handle(_event(_WEAK))

    assert plan.response == "Respuesta normal."


_LISTING = "¿Qué documentos tienes?"
_LISTED = "Tienes 2 documentos: Informe canario; Carta canaria; pregúntame por un nombre o un tema."


async def test_the_listing_question_is_a_document_plan_and_no_model_speaks() -> None:
    """Plan 0093 D-26: the listing cue reaches the answerer as a strong listing cue; the answer is
    spoken as it is and the legacy (model) turn is never asked."""
    legacy = _legacy()
    answerer = _reply(text=_LISTED, found=True)

    plan = await _controller(answerer, _actor(7), legacy=legacy).handle(_event(_LISTING))

    assert (plan.need, plan.status, plan.response) == (
        InformationNeed.DOCUMENT,
        KnowledgeStatus.KNOWN,
        _LISTED,
    )
    legacy.assert_not_awaited()
    assert answerer.await_args is not None
    _, cue, _ = answerer.await_args.args
    assert (cue.strength, cue.listing) == (CueStrength.STRONG, True)


@pytest.mark.parametrize(
    "actor", [_actor(None), _actor(9, role=HouseholdRole.GUEST)], ids=["no face", "visitor"]
)
async def test_nobody_identified_hears_the_generic_denial_for_the_listing(
    actor: ActivePersonContext,
) -> None:
    legacy = _legacy()
    answerer = _reply(text=None, denied=True)

    plan = await _controller(answerer, actor, legacy=legacy).handle(_event(_LISTING))

    assert plan.response == _REFUSAL
    legacy.assert_not_awaited()
    if actor.person_id is None:
        answerer.assert_not_awaited()


# --- the follow-up and the held title (Plan 0093 Task 13, D-27, D-28, threat T1, T3, T4, T7) ------

_FOLLOWUP = "¿Y qué dice el informe sobre la dosis?"
_HELD = "¿Qué dice la epicrisis canaria?"
_ORDINARY = "Ayer la epicrisis canaria se me perdió en la mudanza."
_HELD_CUE = DocumentCue(
    strength=CueStrength.WEAK, named=("epicrisis", "canaria"), query="", outline=True
)


async def _answerer_shape(
    actor: ActivePersonContext, cue: DocumentCue, event: object
) -> DocumentReply:
    raise NotImplementedError


async def _finder_shape(actor: ActivePersonContext, event: object) -> DocumentCue | None:
    raise NotImplementedError


def _answers(**values: object) -> AsyncMock:
    """An answerer double with the real call shape (ruling 8)."""
    return create_autospec(_answerer_shape, return_value=DocumentReply(**values))  # type: ignore[arg-type]  # test values


def _finds(cue: DocumentCue | None) -> AsyncMock:
    return create_autospec(_finder_shape, return_value=cue)


async def test_a_follow_up_reaches_the_answerer_as_a_follow_up_cue() -> None:
    legacy = _legacy()
    answerer = _answers(text=_ANSWER, found=True, source_id=41)

    plan = await _controller(answerer, _actor(7), legacy=legacy).handle(_event(_FOLLOWUP))

    assert (plan.need, plan.response) == (InformationNeed.DOCUMENT, _ANSWER)
    legacy.assert_not_awaited()
    assert answerer.await_args is not None
    _, cue, _ = answerer.await_args.args
    assert (cue.followup, cue.strength) == (True, CueStrength.WEAK)


async def test_a_follow_up_with_no_document_to_read_is_today_s_path() -> None:
    """No slot, another person, a deleted or unreadable source: the answerer finds no scope."""
    legacy = _legacy()
    answerer = _answers(text=None, scope_found=False)

    plan = await _controller(answerer, _actor(7), legacy=legacy).handle(_event(_FOLLOWUP))

    assert plan.response == "Respuesta normal."
    legacy.assert_awaited_once()


async def test_a_follow_up_with_nothing_that_answers_says_the_fixed_phrase_never_the_model() -> (
    None
):
    legacy = _legacy()

    plan = await _controller(_answers(text=None, source_id=41), _actor(7), legacy=legacy).handle(
        _event(_FOLLOWUP)
    )

    assert plan.response == _NOT_FOUND
    legacy.assert_not_awaited()


@pytest.mark.parametrize(
    "actor", [_actor(None), _actor(9, role=HouseholdRole.GUEST)], ids=["no face", "visitor"]
)
async def test_a_follow_up_from_an_unknown_speaker_never_reaches_the_slot(
    actor: ActivePersonContext,
) -> None:
    legacy = _legacy()
    answerer = _answers(text=None, denied=True)  # the real answerer refuses a visitor

    plan = await _controller(answerer, actor, legacy=legacy).handle(_event(_FOLLOWUP))

    assert plan.response == "Respuesta normal."
    if actor.person_id is None:
        answerer.assert_not_awaited()


async def test_a_declined_follow_up_is_resolved_again_with_the_documents_flag_off() -> None:
    seen: list[dict[str, bool]] = []

    def resolver(message: str, **flags: bool) -> object:
        seen.append(flags)
        return resolve_information_need(message, **flags)

    await _controller(_answers(text=None, scope_found=False), _actor(7), resolver=resolver).handle(
        _event(_FOLLOWUP)
    )

    assert [flags.get("documents", False) for flags in seen] == [True, False]


async def test_a_declined_ordinary_weak_cue_is_not_resolved_again() -> None:
    seen: list[dict[str, bool]] = []

    def resolver(message: str, **flags: bool) -> object:
        seen.append(flags)
        return resolve_information_need(message, **flags)

    await _controller(_answers(text=None, scope_found=False), _actor(7), resolver=resolver).handle(
        _event(_WEAK)
    )

    assert len(seen) == 1  # today's path byte for byte


async def test_a_held_title_question_is_answered_from_the_document() -> None:
    legacy = _legacy()
    answerer = _answers(text=_ANSWER, found=True, source_id=41)
    finder = _finds(_HELD_CUE)

    plan = await _controller(answerer, _actor(7), legacy=legacy, finder=finder).handle(
        _event(_HELD)
    )

    assert (plan.need, plan.response) == (InformationNeed.DOCUMENT, _ANSWER)
    legacy.assert_not_awaited()
    assert finder.await_args is not None
    assert answerer.await_args is not None
    actor, event = finder.await_args.args
    assert actor.person_id == 7
    assert event.payload.message == _HELD
    assert answerer.await_args.args[1] is _HELD_CUE


async def test_a_held_title_with_nothing_found_says_the_fixed_phrase_never_the_model() -> None:
    legacy = _legacy()

    plan = await _controller(
        _answers(text=None, source_id=41), _actor(7), legacy=legacy, finder=_finds(_HELD_CUE)
    ).handle(_event(_HELD))

    assert plan.response == _NOT_FOUND
    legacy.assert_not_awaited()


async def test_a_sentence_with_no_question_form_never_looks_at_the_titles() -> None:
    legacy = _legacy()
    finder = _finds(_HELD_CUE)
    answerer = _answers(text=_ANSWER, found=True)

    plan = await _controller(answerer, _actor(7), legacy=legacy, finder=finder).handle(
        _event(_ORDINARY)
    )

    assert plan.response == "Respuesta normal."
    finder.assert_not_awaited()
    answerer.assert_not_awaited()


async def test_a_question_that_names_no_held_title_converses() -> None:
    legacy = _legacy()
    answerer = _answers(text=_ANSWER, found=True)

    plan = await _controller(answerer, _actor(7), legacy=legacy, finder=_finds(None)).handle(
        _event("¿Cómo va el taller?")
    )

    assert plan.response == "Respuesta normal."
    answerer.assert_not_awaited()


@pytest.mark.parametrize(
    "actor",
    [_actor(None), _actor(9, role=HouseholdRole.GUEST), _actor(9, role=HouseholdRole.CHILD)],
    ids=["no face", "visitor", "child"],
)
async def test_nobody_but_the_identified_owner_has_their_titles_compared(
    actor: ActivePersonContext,
) -> None:
    finder = _finds(_HELD_CUE)

    await _controller(_answers(text=_ANSWER, found=True), actor, finder=finder).handle(
        _event(_HELD)
    )

    if actor.person_id is None:
        finder.assert_not_awaited()


async def test_the_finder_only_runs_for_a_message_no_other_rule_took() -> None:
    finder = _finds(_HELD_CUE)
    controller = _controller(_answers(text=_ANSWER, found=True), _actor(7), finder=finder)

    await controller.handle(_event(_WEAK, event_id=1))  # a document cue of its own
    await controller.handle(_event(_RECALL, event_id=2))  # a recall question needs no recall here

    assert finder.await_count == 1  # only the second, which no rule took


async def test_a_held_title_is_a_document_question_before_the_known_name_check() -> None:
    legacy = _legacy()
    names = AsyncMock(return_value=["Zeta"])
    answerer = _answers(text=_ANSWER, found=True)
    cue = DocumentCue(strength=CueStrength.WEAK, named=("zeta",), query="", outline=True)

    plan = await _controller(
        answerer, _actor(7), legacy=legacy, finder=_finds(cue), names=names
    ).handle(_event("¿Cuándo nació Zeta?"))

    assert plan.need is InformationNeed.DOCUMENT
    answerer.assert_awaited_once()


async def test_the_titles_are_read_and_the_answer_runs_once_per_event() -> None:
    finder = _finds(_HELD_CUE)
    answerer = _answers(text=_ANSWER, found=True)
    controller = _controller(answerer, _actor(7), finder=finder)
    event = _event(_HELD)

    await controller.decide(event)
    await controller.decide(event)

    assert (finder.await_count, answerer.await_count) == (1, 1)


async def test_without_the_answerer_the_titles_are_never_read() -> None:
    finder = _finds(_HELD_CUE)
    legacy = _legacy()

    plan = await _controller(None, _actor(7), legacy=legacy, finder=finder).handle(_event(_HELD))

    assert plan.response == "Respuesta normal."
    finder.assert_not_awaited()


async def test_no_title_in_the_words_spends_no_face_and_no_finder() -> None:
    """The titles are compared by text first: the face is judged only when one matches."""
    observed = AsyncMock(return_value=_actor(7))
    finder = _finds(_HELD_CUE)
    legacy = _legacy()
    controller = CognitiveController(
        today=lambda: date(2026, 11, 4),
        now=_now,
        legacy_turn=legacy,
        observed_person_resolver=observed,
        active_person_resolver=AsyncMock(return_value=_actor(7)),
        document_answerer=_answers(text=_ANSWER, found=True),
        held_title_finder=finder,
        held_title_hint=AsyncMock(return_value=False),
    )

    plan = await controller.handle(_event(_HELD))

    assert plan.need is InformationNeed.GENERIC_CONVERSATION
    observed.assert_not_awaited()
    finder.assert_not_awaited()


async def test_an_unfound_prescription_is_never_left_to_the_model() -> None:
    """Plan 0096 Task 4: a weak cue over every document, with nothing found, says so."""
    legacy = _legacy()

    plan = await _controller(_reply(text=None), _actor(7), legacy=legacy).handle(
        _event("¿Qué me recetaron para la tos?")
    )

    assert plan.response == _NOT_FOUND
    legacy.assert_not_awaited()


@pytest.mark.parametrize(
    "message, need",
    [
        ("¿Tengo algo sobre el cumpleaños de mi hija?", InformationNeed.PROTECTED_HOUSEHOLD),
        ("¿Qué me recetaron para el cumpleaños de mi hija?", InformationNeed.PROTECTED_HOUSEHOLD),
        ("¿Tengo algo sobre cuál es mi contraseña del wifi?", InformationNeed.SECRET_VALUE),
    ],
)
async def test_a_weak_cue_over_every_document_yields_to_the_protected_rules(
    message: str, need: InformationNeed
) -> None:
    """The commit security review of Plan 0096 Task 4: such a cue names no document, so it must
    not take a protected question away from its rule and leave a stranger with the model."""
    legacy = _legacy()
    answerer = _reply(text=None, denied=True)

    async def observe(_event: object) -> ActivePersonContext:
        return _actor(None, HouseholdRole.UNKNOWN)

    plan = await CognitiveController(
        today=lambda: date(2026, 11, 4),
        now=_now,
        legacy_turn=legacy,
        observed_person_resolver=observe,
        document_answerer=answerer,
        secret_guard=True,
    ).handle(_event(message))

    assert plan.need is need
    legacy.assert_not_awaited()
    answerer.assert_not_awaited()


# --- a question with no cue (Plan 0096 Task 2, ADR 0044 decisions 1 and 2) -------------------------

_UNCUED = "¿Para qué sirve el losartán?"


def _uncued_controller(
    documents: AsyncMock | None, actor: ActivePersonContext | None = None, **wired: object
) -> CognitiveController:
    async def observe(_event: object) -> ActivePersonContext:
        return actor or _actor(7)

    return CognitiveController(
        today=lambda: date(2026, 11, 4),
        now=_now,
        legacy_turn=wired.pop("legacy", None) or _legacy(),  # type: ignore[arg-type]  # a test double
        observed_person_resolver=observe,
        document_answerer=documents,
        **{"uncued_documents": True, **wired},  # type: ignore[arg-type]  # test doubles
    )


async def test_an_ordinary_question_is_asked_of_the_documents_once() -> None:
    answerer = _reply(text=_ANSWER, found=True)
    legacy = _legacy()
    controller = _uncued_controller(answerer, legacy=legacy)
    event = _event(_UNCUED)

    first, second = await controller.decide(event), await controller.handle(event)

    assert (first, second.need, second.response) == (second, InformationNeed.DOCUMENT, _ANSWER)
    answerer.assert_awaited_once()
    assert answerer.await_args is not None
    assert answerer.await_args.args[1].uncued
    legacy.assert_not_awaited()


@pytest.mark.parametrize(
    "reply",
    [
        {"text": None},
        {"text": None, "scope_found": False},
        {"text": None, "denied": True},
    ],
    ids=["nothing", "no-scope", "denied"],
)
async def test_no_answer_is_ordinary_conversation(reply: dict[str, object]) -> None:
    answerer = _reply(**reply)
    controller = _uncued_controller(answerer)
    event = _event(_UNCUED)

    assert await controller.decide(event) is None
    assert (await controller.handle(event)).response == "Respuesta normal."
    answerer.assert_awaited_once()


@pytest.mark.parametrize("message", ["Hoy fui al cerro.", "Cuéntame un chiste.", "¿Cómo estás?"])
async def test_a_statement_or_small_talk_asks_no_document(message: str) -> None:
    answerer = _reply(text=_ANSWER, found=True)

    assert await _uncued_controller(answerer).decide(_event(message)) is None
    answerer.assert_not_awaited()


async def test_the_switch_off_or_no_answerer_is_today() -> None:
    answerer = _reply(text=_ANSWER, found=True)

    assert (
        await _uncued_controller(answerer, uncued_documents=False).decide(_event(_UNCUED)) is None
    )
    assert await _uncued_controller(None).decide(_event(_UNCUED)) is None
    answerer.assert_not_awaited()


async def test_a_stranger_reaches_no_document() -> None:
    answerer = _reply(text=_ANSWER, found=True)
    stranger = _actor(None, HouseholdRole.UNKNOWN)

    assert await _uncued_controller(answerer, stranger).decide(_event(_UNCUED)) is None
    answerer.assert_not_awaited()


async def test_a_turn_another_branch_took_asks_no_uncued_document() -> None:
    answerer = _reply(text=None, scope_found=False)
    recall = AsyncMock(return_value=RecallReply(text="Me contaste algo."))
    controller = _uncued_controller(
        answerer, recall_answerer=recall, household_names=AsyncMock(return_value=("Zuzú",))
    )

    for taken in (_RECALL, "¿Cuándo nació Zuzú?", "¿Qué día es hoy?"):
        await controller.decide(_event(taken))
    answerer.assert_not_awaited()

    await controller.decide(_event(_WEAK))  # a cued document that is not held converses as today
    assert [call.args[1].uncued for call in answerer.await_args_list] == [False]


async def test_a_reserved_title_is_said_before_any_search_and_once() -> None:
    answerer = _reply(text=_ANSWER, found=True)
    reserved = AsyncMock(return_value=True)
    controller = _uncued_controller(answerer, reserved_title=reserved)
    event = _event(_UNCUED)

    await controller.decide(event)
    plan = await controller.handle(event)

    assert (plan.need, plan.response) == (InformationNeed.DOCUMENT, DOCUMENT_RESERVED)
    reserved.assert_awaited_once()
    answerer.assert_not_awaited()


async def test_a_stranger_has_no_reserved_title_compared() -> None:
    reserved = AsyncMock(return_value=True)
    controller = _uncued_controller(
        _reply(text=None), _actor(None, HouseholdRole.UNKNOWN), reserved_title=reserved
    )

    assert await controller.decide(_event(_UNCUED)) is None
    reserved.assert_not_awaited()
