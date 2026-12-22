"""The guard that keeps a model sentence from claiming what did not happen (Plans 0064, 0094).

Nothing the model says stores anything: only the deterministic promotion of Plan 0063 does. A
model sentence that says it saved, registered or noted something is therefore false, and the
guard replaces it. The lexicon is closed and exact, so these tests pin both sides: what is
a claim and what, by construction, is not. Plan 0094 adds two lexicons of the same kind: a
document the model cannot have read, and an action the robot cannot do.
"""

import pytest
from server.claim_guard import (
    ACTION_REPLACEMENT,
    DOCUMENT_REPLACEMENT,
    REPLACEMENT,
    REPLACEMENTS,
    claims_a_document_source,
    claims_memory_action,
    neutralize_memory_claims,
    promises_an_action,
    replace_if_claim,
)

pytestmark = pytest.mark.unit

_CLAIMS = [
    "El café siempre será guardado.",
    "El café está registrado.",
    "Lo guardé.",
    "No te preocupes, ya lo guardé.",
    "Lo anoto en mi memoria.",
    "Lo recordaré siempre.",
    "Ya lo tengo guardado.",
    "Lo he registrado.",
    "Eso lo anoté.",
    "Ya quedó guardado.",
    "Todo queda almacenado.",
    "Las memoricé.",
    "Esto lo apunto.",
    "Me acordaré de eso.",
    "Será registrada tu preferencia.",
    "LO GUARDÉ.",
    # Past and perfect forms need no pronoun object (review of Plan 0064).
    "Guardé tu café en mi memoria.",
    "He guardado tu gusto.",
    "Anoté que te gusta el mate.",
    "Ya guardé que te gusta el café.",
    "Tomé nota de tu gusto.",
    "Se ha guardado.",
    # The present tense of «tomar nota» is the same claim (Plan 0067, Task 6).
    "Genial, te tomo nota.",
    "Tomo nota.",
    "Ya tomo nota de eso.",
    "Tomaré nota.",
    # A question mark only exempts the question itself, not a claim before it.
    "Lo guardé, ¿quieres algo más?",
    "Listo, lo guardé, ¿y tú?",
]

_NOT_CLAIMS = [
    "Anotado.",
    "Guardado.",
    "¿Quieres que lo guarde?",
    "¿Ya lo guardé?",
    "No lo he guardado.",
    "Todavía no lo guardo.",
    "Nunca lo anoto sin preguntarte.",
    "Puedo guardar silencio.",
    "Guarda tus llaves.",
    "Recuerdo que me dijiste que hace calor.",
    "Eso no lo he guardado.",
    "Lo guardaría si me lo pides.",
    "Hoy hace calor.",
    "La mesa está ordenada.",
    "El mate es una bebida caliente.",
    "Me alegra verte.",
    "¿Quieres que lo guarde? Dime: sí, autorizo.",
    # An offer or a condition is not a claim to have saved.
    "Si quieres, lo guardo.",
    "Si quieres, tomo nota.",
    "No tomo nota de eso.",
    "Tampoco tomo nota.",
    "Tampoco lo guardé.",
    "¿Quieres que tome nota?",
    "Lo guardaré cuando me lo pidas.",
    "Aún no lo he guardado, pero lo guardaré si me lo pides.",
    "Nunca lo he guardado ni lo guardaré.",
    "¿Lo guardé, o no?",
]


@pytest.mark.parametrize("sentence", _CLAIMS)
def test_a_sentence_that_says_it_stored_something_is_a_claim(sentence: str) -> None:
    assert claims_memory_action(sentence)
    assert replace_if_claim(sentence) == REPLACEMENT


@pytest.mark.parametrize("sentence", _NOT_CLAIMS)
def test_everything_else_is_not_a_claim(sentence: str) -> None:
    assert not claims_memory_action(sentence)
    assert replace_if_claim(sentence) == sentence


def test_the_lexicon_is_exact_about_accents() -> None:
    """«guardé» (I saved) is a claim; «guarde» (that I save) is a question or an offer."""
    assert claims_memory_action("Lo guardé.")
    assert not claims_memory_action("Quieres que lo guarde.")


def test_a_negation_close_before_the_match_cancels_it_but_a_distant_one_does_not() -> None:
    assert not claims_memory_action("No lo guardé.")
    assert not claims_memory_action("Aún no lo he guardado.")
    assert claims_memory_action("No te preocupes, ya lo guardé.")


def test_the_replacement_is_not_itself_a_claim() -> None:
    assert not claims_memory_action(REPLACEMENT)
    assert replace_if_claim(REPLACEMENT) == REPLACEMENT


def test_only_the_claiming_sentence_of_a_reply_is_replaced() -> None:
    text = "Qué buen gusto. Lo guardé en mi memoria. ¿Y qué más te gusta?"

    assert neutralize_memory_claims(text) == (f"Qué buen gusto. {REPLACEMENT} ¿Y qué más te gusta?")


def test_consecutive_claims_collapse_into_one_replacement() -> None:
    assert neutralize_memory_claims("Lo guardé. Lo anoté. Lo he registrado.") == REPLACEMENT


def test_a_claim_in_the_unterminated_tail_is_replaced() -> None:
    assert neutralize_memory_claims("Hola. Lo guardé") == f"Hola. {REPLACEMENT}"


@pytest.mark.parametrize("text", ["", "Hola, ¿cómo estás?", "Anotado.", "Sin punto final"])
def test_a_reply_without_a_claim_is_returned_unchanged(text: str) -> None:
    assert neutralize_memory_claims(text) == text


@pytest.mark.parametrize(
    "sentence",
    [
        "Según tu documentación, la placa tiene 30 pines.",
        "Según tus documentos, vence en marzo.",
        "De acuerdo con tu manual, se limpia con vinagre.",
        "Tu documento dice que son tres dosis.",
        "En tu documento aparece la fecha.",
        "Tu documentación dice que son 30 pines.",
        "En tu documentación aparece eso.",
    ],
)
def test_a_document_source_the_model_cannot_have_read_is_replaced(sentence: str) -> None:
    assert claims_a_document_source(sentence)
    assert replace_if_claim(sentence) == DOCUMENT_REPLACEMENT


@pytest.mark.parametrize(
    "sentence",
    [
        "Solo mantendré la última nota.",
        "Lo borraré ahora.",
        "Eliminaré ese archivo.",
        "Ya lo envié.",
        "Te lo cambio enseguida.",
        "Ya lo olvidé.",
    ],
)
def test_an_action_the_robot_cannot_do_is_replaced(sentence: str) -> None:
    assert promises_an_action(sentence)
    assert replace_if_claim(sentence) == ACTION_REPLACEMENT


@pytest.mark.parametrize(
    "sentence",
    [
        "Me contaste que renovaste tu documento.",
        "Según tus notas, fuiste al cine.",
        "Todo cambio cuesta.",
        "Ese cambio te ayudará.",
        "Ese envío llega mañana.",
        "Esa carga pesa.",
        "¿Quieres que lo busque en tus documentos?",
        "Si quieres, lo borro.",
        "No lo borraré.",
        "Entendido.",
        "Mantén la calma.",
        "Es verdad, lo mantengo.",
        "Mantendré la calma.",
        "No te preocupes, lo mantendré en secreto.",
        "Perdona, olvidé tu nombre.",
    ],
)
def test_what_is_not_a_document_source_or_an_action_stays(sentence: str) -> None:
    assert not claims_a_document_source(sentence)
    assert not promises_an_action(sentence)
    assert replace_if_claim(sentence) == sentence
    assert neutralize_memory_claims(sentence) == sentence


def test_a_condition_cancels_a_promised_action_but_not_one_said_as_done() -> None:
    assert not promises_an_action("Cuando me lo pidas, lo borraré.")
    assert promises_an_action("Si no me equivoco, ya lo envié.")


def test_a_run_of_equal_replacements_collapses() -> None:
    text = "Según tus documentos, sí. Según tu manual, no."

    assert neutralize_memory_claims(text) == DOCUMENT_REPLACEMENT


def test_different_replacements_are_all_kept() -> None:
    text = "Lo guardé. Según tu manual, no. Lo borraré ahora."

    assert neutralize_memory_claims(text) == (
        f"{REPLACEMENT} {DOCUMENT_REPLACEMENT} {ACTION_REPLACEMENT}"
    )


@pytest.mark.parametrize("replacement", sorted(REPLACEMENTS))
def test_no_replacement_is_itself_replaced(replacement: str) -> None:
    assert replace_if_claim(replacement) == replacement
