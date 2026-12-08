"""Unit tests for the P0.3 response-plan contracts."""

from datetime import date

from pydantic import ValidationError
import pytest
from server.cognition import ResponsePlan, TextTurnPayload
from server.cognition.models import KnowledgeStatus
from server.cognition.response_plan import (
    InformationNeed,
    ResponseClaim,
    ResponseSource,
    ToolResult,
    spoken_text,
)


def test_response_plan_is_immutable_and_uses_existing_knowledge_status() -> None:
    """Reject a mutable response plan or a duplicate status vocabulary."""
    payload = TextTurnPayload(message="¿Qué fecha es hoy?", conversation_id="web-primary")
    result = ToolResult(
        tool_name="get_current_date",
        status=KnowledgeStatus.KNOWN,
        value=date(2026, 8, 12).isoformat(),
    )
    plan = ResponsePlan(
        need=InformationNeed.CURRENT_DATE,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response="Hoy es 2026-08-12.",
        tool_results=(result,),
    )

    assert payload.message == "¿Qué fecha es hoy?"
    assert plan.status is KnowledgeStatus.KNOWN
    assert plan.tool_results == (result,)
    with pytest.raises(ValidationError, match="frozen"):
        plan.response = "Otra respuesta"


def test_response_plan_rejects_known_claim_without_known_tool_result() -> None:
    """Reject a factual claim that no deterministic result can support."""
    with pytest.raises(ValueError, match="known claim"):
        ResponsePlan(
            need=InformationNeed.CURRENT_DATE,
            status=KnowledgeStatus.KNOWN,
            source=ResponseSource.DETERMINISTIC,
            response="Hoy es 2026-08-12.",
            claims=(
                ResponseClaim(
                    text="La fecha actual es 2026-08-12.",
                    status=KnowledgeStatus.KNOWN,
                    tool_name="get_current_date",
                ),
            ),
        )


def _plan(need: InformationNeed, status: KnowledgeStatus, response: str) -> ResponsePlan:
    return ResponsePlan(
        need=need, status=status, source=ResponseSource.DETERMINISTIC, response=response
    )


@pytest.mark.parametrize("need", [InformationNeed.DOCUMENT, InformationNeed.PAPER_QUESTION])
def test_a_known_document_or_paper_answer_is_spoken_in_words(need: InformationNeed) -> None:
    """Plan 0092 Task 14: only the spoken string changes; the plan's response is untouched."""
    plan = _plan(need, KnowledgeStatus.KNOWN, "Según Canario Uno: tome 500 mg c/8 h VO.")

    assert spoken_text(plan) == (
        "Según Canario Uno: tome quinientos miligramos cada ocho horas por vía oral."
    )
    assert plan.response == "Según Canario Uno: tome 500 mg c/8 h VO."


@pytest.mark.parametrize(
    "need, status",
    [
        (InformationNeed.DOCUMENT, KnowledgeStatus.UNKNOWN),
        (InformationNeed.PAPER_QUESTION, KnowledgeStatus.UNKNOWN),
        (InformationNeed.GENERIC_CONVERSATION, KnowledgeStatus.KNOWN),
        (InformationNeed.CURRENT_DATE, KnowledgeStatus.KNOWN),
        (InformationNeed.READ_TEXT, KnowledgeStatus.KNOWN),
    ],
)
def test_every_other_plan_is_spoken_as_written(
    need: InformationNeed, status: KnowledgeStatus
) -> None:
    plan = _plan(need, status, "Tome 500 mg c/8 h VO.")

    assert spoken_text(plan) == "Tome 500 mg c/8 h VO."


def test_cognition_package_exports_response_contracts() -> None:
    """Keep adapters importing turn contracts from the vocabulary package."""
    assert ResponsePlan.__name__ == "ResponsePlan"
    assert TextTurnPayload.__name__ == "TextTurnPayload"
