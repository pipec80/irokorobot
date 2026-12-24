"""Plan 0094 Task 11: «¿qué es X?» answers with the sentence that defines X.

Seen on hardware: every sentence naming X tied, and the hit order picked a wiring sentence over
the definition. Invented text only.
"""

from __future__ import annotations

import random

import httpx
import pytest
from server.cognition.definition_cues import defined_term, defines
from server.cognition.document_cues import classify_document_cue
from server.cognition.held_titles import held_title_cue
from server.memory.document_answer import holds_a_definition, word_document
from server.memory.document_search import _definitions_first
from server.memory.document_store import DocumentHit, DocumentSearch, DocumentSection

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


@pytest.mark.parametrize(
    "question",
    [
        "Iroko, ¿qué es un relé?",
        "Oye, dime qué es un relé",
        "A ver, ¿qué es un relé?",
        "¿Y qué es un relé?",
        "Por favor, ¿qué es un relé?",
        "¿Qué es un relé, por favor?",
        "¿Qué es un relé del manual?",
        "Según mis documentos, ¿qué es un relé?",
        "Según el manual del farol, ¿qué es un relé?",
        "Según el manual de la lavadora ¿qué es un relé?",
        "Según el manual básico del farol, ¿qué es un relé?",
        "En mis papeles, ¿qué es un relé?",
        "En el informe canario 2, ¿qué es un relé?",
        "Busca en el manual del farol qué es un relé",
        "Búscame en mi documentación qué significa relé",
        "Dime según mi documentación qué es un relé",
    ],
)
def test_a_definition_question_may_say_where_to_look(question: str) -> None:
    assert defined_term(question) == ("rele",)


@pytest.mark.parametrize(
    "question",
    [
        "¿Para qué es el losartán?",
        "¿De qué es la pastilla?",
        "¿A qué hora dice que es la cita?",
        "¿Cuánto dice que es el total?",
        "Según mi documentación, ¿para qué es el losartán?",
        "Según el manual del farol, ¿de qué es la pastilla?",
        "Según el manual del farol dice que es un relé",
        "En mis papeles dice que es un relé",
        "El manual dice qué es un relé",
        "La lámpara parpadea, ¿qué es un relé?",
        "Según mis documentos la lámpara parpadea, ¿qué es un relé?",
        "Según el manual del farol hay algo que es un relé",
        "¿Sabes qué es un relé?",
        "No sé qué es un relé",
        "Según mis documentos, ¿sabes qué es un relé?",
        "Según mi documentación me pregunto qué es un relé",
        "Según mis papeles creo que es un relé",
        "Según el manual creo que es un relé",
        "Según el manual del farol sabes qué es un relé",
        "En el manual me dijeron que es un relé",
    ],
)
def test_anything_else_before_it_is_no_definition_question(question: str) -> None:
    assert defined_term(question) is None


@pytest.mark.parametrize(
    "sentence",
    [
        "Relés Un relé es un interruptor.",
        "Sensor de luz (LDR - Light Dependent Resistor) Un relé es un sensor.",
        "- Un relé es una llave.",
        "«Un relé es una llave».",
        "Sirve de llave; el relé es un interruptor.",
        "Buzzer (avisador) El relé es una llave.",
        "No hay fallas, un relé es una llave.",
    ],
)
def test_a_term_at_the_start_of_a_clause_is_defined(sentence: str) -> None:
    assert defines(sentence, ("rele",))


@pytest.mark.parametrize(
    "sentence, term",
    [
        ("El módulo relé es una placa.", "rele"),
        ("La alta presión es un riesgo.", "presion"),
        ("Bomba insulina es un aparato.", "insulina"),
        ("Este relé es un modelo antiguo.", "rele"),
        ("Ningún relé es un juguete.", "rele"),
        ("Ninguna alarma es un juguete.", "alarma"),
        ("Tampoco El relé es un juguete.", "rele"),
        ("No todo relé es una llave.", "rele"),
        ("Aquí no El relé es un adorno.", "rele"),
        ("El relé es el que falla.", "rele"),
        ("La alarma es la que suena.", "alarma"),
        ("La presión es una vez al día.", "presion"),
        ("Los relés son unas dos veces al día.", "rele"),
    ],
)
def test_what_is_no_definition(sentence: str, term: str) -> None:
    assert not defines(sentence, (term,))


@pytest.mark.parametrize(
    "question, term",
    [
        ("Según mi documentación, ¿qué es un relé?", ("rele",)),
        ("Según mi documentación, ¿para qué es un relé?", None),
        ("En el manual del farol, ¿qué es un relé?", ("rele",)),
    ],
)
def test_the_cue_carries_the_term_of_the_whole_question(
    question: str, term: tuple[str, ...] | None
) -> None:
    cue = classify_document_cue(question)

    assert cue is not None
    assert cue.term == term


def test_a_held_title_cue_carries_the_term_too() -> None:
    cue = held_title_cue("¿Qué es un relé del manual del farol?", ["Farol"])

    assert cue is not None
    assert cue.term == defined_term("¿Qué es un relé del manual del farol?")


_DEFINITIONS = ("Un relé es un interruptor canario.", "Relé significa llave gobernada.")
_OTHERS = (
    "El relé del farol se ajusta según el manual.",
    "El módulo relé es una placa del farol.",
    "Conecta el relé al farol del patio.",
    "El farol no necesita el relé.",
    "Tampoco El relé es un juguete.",
    "El relé es el que falla en el farol.",
)
_OPENINGS = ("", "Iroko, ", "Según mi documentación, ", "Según el manual del farol, ")


def _quoted(question: str, sections: list[DocumentSection]) -> str:
    hits = tuple(DocumentHit(section, 0.2) for section in sections)
    search = DocumentSearch(scope_found=True, hits=hits)
    coroutine = word_document(_CLIENT, question, search)
    try:
        coroutine.send(None)
    except StopIteration as done:
        return str(done.value)
    raise AssertionError("the answer awaited something")


_CLIENT = httpx.AsyncClient()


def test_whenever_the_search_reorders_the_answer_quotes_that_definition() -> None:
    reordered = 0
    for seed in range(3000):
        rng = random.Random(seed)  # noqa: S311 - a reproducible canary, not a secret
        sections = []
        for index in range(rng.randint(2, 4)):
            pool = (*_OTHERS, *_OTHERS, *_DEFINITIONS)
            body = " ".join(rng.choices(pool, k=rng.randint(1, 3)))
            section = DocumentSection(
                id=index + 1,
                source_id=rng.choice((1, 1, 2)),
                position=index,
                title="Cuaderno canario",
                heading="",
                body=body,
                page_from=1,
            )
            sections.append(section)
        question = f"{rng.choice(_OPENINGS)}¿qué es un relé?"
        term = defined_term(question)
        assert term is not None
        ordered = [s for s, _ in _definitions_first(term, [(s, 0.2) for s in sections])]
        first = ordered[0]
        if not holds_a_definition(first.body, term):
            continue
        reordered += first is not sections[0]

        answer = _quoted(question, ordered[:3])

        said = [d for d in _DEFINITIONS if d in first.body]
        assert any(d in answer for d in said), (seed, question, first.body, answer)
    assert reordered > 300
