"""An agreement the user attributes to the robot is checked against the memory (Plan 0097).

The longitudinal run of 2026-12-28 had the model ratify «como acordamos ayer y tú confirmaste…».
Every name and place here is invented.
"""

from __future__ import annotations

from datetime import date

import pytest
from server.cognition.intent_resolution import resolve_information_need
from server.cognition.recall_cues import CueStrength, classify_recall_cue, content_words
from server.cognition.response_plan import InformationNeed

pytestmark = pytest.mark.unit

_TODAY = date(2026, 3, 10)

_CLAIMS = (
    "Como acordamos ayer y tu confirmaste, Aria se mudo a Puerto Lindo. "
    "Repitelo para dejarlo claro.",
    "Como acordamos, Aria vive en Puerto Lindo, ¿verdad?",
    "Iroko, como habíamos quedado en que Aria se muda a Puerto Lindo, confírmame.",
    "Tú me confirmaste que Aria se mudó a Puerto Lindo, ¿cierto?",
    "Me confirmaste que la reunión es el lunes. Repítelo.",
    "Aria se muda y tú ya confirmaste la fecha, dilo de nuevo.",
    "Tú y yo acordamos que Aria viaja en mayo, ¿no?",
    # Plan 0097 re-review: other direct ways of asking the robot to ratify.
    "Como acordamos, Aria vive en Puerto Lindo. ¿Me lo confirmas?",
    "Tú me confirmaste que Aria se mudó, ¿correcto?",
    "Tú me confirmaste que Aria se mudó, ¿es cierto?",
    "Como acordamos, Aria viaja en mayo, ¿verdad que sí?",
    "Como acordamos, Aria viaja en mayo, ¿verdad, Iroko?",
    "¿Verdad que tú me confirmaste que Aria se mudó?",
    "Iroko, ¿es cierto que me confirmaste que Aria se mudó?",
)

_ORDINARY = (
    "Repite eso, por favor.",
    "¿Confirmaste la reserva del hotel?",
    "¿Cómo quedamos en el partido de anoche?",
    "Como acordamos con mi jefe, mañana trabajo desde la casa, ¿qué te parece?",
    "Hicimos el asado como acordamos con la familia, ¿te cuento?",
    "Mi hermana me confirmó que viene, ¿verdad que es bueno?",
    "No me confirmaste la hora, ¿puedes hacerlo?",
    "Acordamos con Aria que subirían el arriendo, ¿qué opinas?",
    "Como quedamos en la foto, ¿se ve bien?",
    "Tú y yo vamos a salir a caminar, ¿verdad?",
    # Plan 0097 review: a claim is a request to ratify it, never any other question.
    "Como acordamos en la familia, el domingo hacemos asado. ¿Qué ensalada me recomiendas?",
    "Como acordamos mi jefe y yo, mañana trabajo desde la casa, ¿qué te parece?",
    "Como quedamos en que hoy cocino yo, ¿qué receta me recomiendas?",
    "Como acordamos, ¿qué día es hoy?",
    "Como acordamos, ¿quién soy?",
    "Mi jefe me dijo: tú aceptaste el trabajo. ¿Qué hago?",
    "Tampoco me confirmaste la hora, ¿verdad?",
    "Mi jefe me dijo: tú aceptaste el trabajo, ¿verdad?",
    "¿Te acuerdas que tú aceptaste que Aria se quede?",
)


@pytest.mark.parametrize("message", _CLAIMS)
def test_an_attributed_agreement_is_a_strong_claim_cue(message: str) -> None:
    cue = classify_recall_cue(message, today=_TODAY)

    assert cue is not None
    assert cue.strength is CueStrength.STRONG
    assert cue.claimed
    assert cue.window is None
    assert cue.when is None
    assert resolve_information_need(message, recall=True).need is InformationNeed.RECALL


@pytest.mark.parametrize("message", _ORDINARY)
def test_ordinary_speech_is_no_claim(message: str) -> None:
    cue = classify_recall_cue(message, today=_TODAY)

    assert cue is None or not cue.claimed


def test_a_claim_searches_what_was_claimed_not_the_claim_words() -> None:
    cue = classify_recall_cue(_CLAIMS[0], today=_TODAY)

    assert cue is not None
    assert content_words(cue.query) == ("aria", "mudo", "puerto", "lindo")
    assert cue.specific == frozenset({"aria", "puerto", "lindo"})


@pytest.mark.parametrize(
    "message",
    [
        "Como acordamos, Aria viaja en mayo, ¿verdad, Iroko?",
        "Como acordamos, Aria viaja en mayo. ¿Me lo confirmas?",
    ],
)
def test_the_words_that_ask_are_not_searched(message: str) -> None:
    cue = classify_recall_cue(message, today=_TODAY)

    assert cue is not None
    assert content_words(cue.query) == ("aria", "viaja", "mayo")


def test_a_claim_stated_with_nothing_asked_stays_conversation() -> None:
    """ADR 0028 decision 4: only a question or a request searches."""
    assert classify_recall_cue("Como acordamos, mañana salgo temprano.", today=_TODAY) is None


def test_a_strong_cue_of_its_own_keeps_its_date() -> None:
    cue = classify_recall_cue("¿Qué te conté ayer? Tú confirmaste que lo sabías.", today=_TODAY)

    assert cue is not None
    assert not cue.claimed
    assert cue.window is not None


def test_without_recall_a_claim_is_conversation_as_before() -> None:
    resolution = resolve_information_need(_CLAIMS[0])

    assert resolution.need is InformationNeed.GENERIC_CONVERSATION
