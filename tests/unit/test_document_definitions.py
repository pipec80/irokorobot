"""Plan 0094 Task 11: «¿qué es X?» answers with the sentence that defines X.

Seen on hardware: every sentence naming X tied, and the hit order picked a wiring sentence over
the definition. Invented text only.
"""

from __future__ import annotations

import pytest
from server.memory.document_definitions import defined_term, defines

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "question, term",
    [
        ("que es un rele", ("rele",)),
        ("Según mi documentación, ¿qué es un relé?", ("rele",)),
        ("¿Qué son los zumbadores?", ("zumbadores",)),
        ("Busca en mis documentos qué significa LDR", ("ldr",)),
        ("¿Qué quiere decir centrifugado?", ("centrifugado",)),
        ("Según mis documentos, ¿qué es el monitor serie?", ("monitor", "serie")),
        ("¿Qué es una ley de Ohm según mis documentos?", ("ley", "de", "ohm")),
        ("¿Qué es el tambor en el manual de la lavadora?", ("tambor",)),
    ],
)
def test_a_definition_question_names_its_term(question: str, term: tuple[str, ...]) -> None:
    assert defined_term(question) == term


@pytest.mark.parametrize(
    "question",
    [
        "¿Cómo se conecta un relé?",
        "¿Qué dice sobre el relé?",
        "¿Qué pin usa el relé?",
        "¿Qué es eso?",
        "¿Qué es lo que dice de la garantía?",
        "¿Qué es?",
        "",
    ],
)
def test_any_other_question_names_no_term(question: str) -> None:
    assert defined_term(question) is None


@pytest.mark.parametrize(
    "sentence",
    [
        "Un relé es un interruptor canario gobernado por una señal.",
        "Relés Un relé es un interruptor canario.",
        "El relé es el interruptor del farol.",
        "Los relés son unos interruptores canarios.",
        "Un relé (también llamado llave) es un interruptor.",
        "Un relé[11] es una llave eléctrica.",
        "Relé (llave) [3] es aquella pieza que cierra.",
        "Relé significa llave gobernada.",
        "Un relé se define como una llave gobernada.",
        "Un relé consiste en una bobina y una lámina.",
        "Relé se refiere a toda llave gobernada.",
        "Un relé se refiere al mando de una llave.",
        "En el taller canario, ayer: un relé es una llave.",
        "Buzzer Un relé es una llave.",
        "UN RELÉ ES UNA LLAVE.",
    ],
)
def test_a_sentence_that_defines_the_term(sentence: str) -> None:
    assert defines(sentence, ("rele",))


@pytest.mark.parametrize(
    "sentence",
    [
        "El relé es activado desde otro pin.",
        "El relé, es un decir, falla.",
        "La bobina del relé es un electroimán.",
        "El contacto de un relé es la lámina.",
        "Lo que está conectado al relé es un farol.",
        "Verifica que el relé es un modelo de cinco voltios.",
        "Si el relé es el antiguo, cámbialo.",
        "¿El relé es un interruptor o un sensor?",
        "Un relé no es un transistor.",
        "Un relé es muy útil.",
        "Un relevo es un turno.",
        "Con un relé se controla una lámpara.",
        "Usar un relé es una buena forma de encender el farol.",
        "Cambiar el relé significa abrir el farol.",
    ],
)
def test_a_sentence_that_does_not_define_the_term(sentence: str) -> None:
    assert not defines(sentence, ("rele",))


@pytest.mark.parametrize(
    "sentence, term",
    [
        ("Un zumbador es un avisador.", ("zumbadores",)),
        ("Los zumbadores son unos avisadores.", ("zumbador",)),
        ("Una variable es una caja.", ("variables",)),
        ("El monitor serie es una ventana de texto.", ("monitor", "serie")),
    ],
)
def test_singular_and_plural_are_the_same_term(sentence: str, term: tuple[str, ...]) -> None:
    assert defines(sentence, term)


@pytest.mark.parametrize(
    "sentence, term",
    [
        ("Un controlador es un circuito.", ("contrato",)),
        ("La comunicación en serie es un método.", ("monitor", "serie")),
        ("El monitor es una pantalla.", ("monitor", "serie")),
    ],
)
def test_another_word_is_not_the_term(sentence: str, term: tuple[str, ...]) -> None:
    assert not defines(sentence, term)
