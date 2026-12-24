"""The document cue: a closed grammar, no model (Plan 0088 Task B5, D-11).

Strong when the owner's possession is said («mis documentos», «mi manual»), weak otherwise; a weak
cue whose title step finds no document falls through to conversation (decided by the search).
"""

from __future__ import annotations

from datetime import date

import pytest
from server.cognition.document_cues import (
    DocumentCue,
    NamedDate,
    classify_document_cue,
    is_reading_request,
    uncued_cue,
)
from server.cognition.intent_resolution import resolve_information_need
from server.cognition.recall_cues import CueStrength
from server.cognition.response_plan import InformationNeed

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "message, strength, named, query",
    [
        (
            "¿Qué dice el manual de la lavadora sobre el filtro de pelusas?",
            CueStrength.WEAK,
            ("manual", "lavadora"),
            "el filtro de pelusas",
        ),
        (
            "¿Qué dice mi receta del pan sobre la levadura?",
            CueStrength.STRONG,
            ("receta", "pan"),
            "la levadura",
        ),
        (
            "¿Qué dice la guía de cuidados de la rodilla acerca del hielo?",
            CueStrength.WEAK,
            ("guia", "cuidados", "rodilla"),
            "hielo",
        ),
        (
            "En el manual de la lavadora, ¿cuánto dura la garantía?",
            CueStrength.WEAK,
            ("manual", "lavadora"),
            "cuanto dura la garantia",
        ),
        (
            "en mi receta del pan cuánto reposa la masa",
            CueStrength.STRONG,
            ("receta", "pan"),
            "cuanto reposa la masa",
        ),
        (
            "Según mis documentos, ¿cuándo vence el pasaporte?",
            CueStrength.STRONG,
            (),
            "cuando vence el pasaporte",
        ),
        (
            "Busca en mis papeles el horario del gimnasio.",
            CueStrength.STRONG,
            (),
            "el horario del gimnasio",
        ),
        (
            "Según mi documentación, ¿cuántos pines GPIO tiene la placa?",
            CueStrength.STRONG,
            (),
            "cuantos pines gpio tiene la placa",
        ),
        (
            "según mi documento quédate con la última nota",
            CueStrength.STRONG,
            (),
            "quedate con la ultima nota",
        ),
        (
            "Busca en mi documentación el horario del gimnasio.",
            CueStrength.STRONG,
            (),
            "el horario del gimnasio",
        ),
    ],
)
def test_each_shape_gives_its_strength_names_and_query(
    message: str, strength: CueStrength, named: tuple[str, ...], query: str
) -> None:
    cue = classify_document_cue(message)

    assert cue is not None
    assert (cue.strength, cue.named, cue.query) == (strength, named, query)
    assert isinstance(cue, DocumentCue)


@pytest.mark.parametrize(
    "message",
    [
        "Me leí el manual de la lavadora.",
        "¿Qué dice el manual?",
        "¿Qué dice el doctor sobre la rodilla?",
        "¿Qué dice la receta del pan?",
        "El manual de la lavadora es largo.",
        "¿Qué te conté del manual de la lavadora?",
        "Según mi papel en la obra, debo llegar temprano.",
        "",
    ],
)
def test_the_traps_are_no_cue(message: str) -> None:
    assert classify_document_cue(message) is None


@pytest.mark.parametrize(
    "message, strength, named",
    [
        ("¿Qué temas trae el manual de la lavadora?", CueStrength.WEAK, ("manual", "lavadora")),
        ("¿Qué temas tiene el manual de la lavadora?", CueStrength.WEAK, ("manual", "lavadora")),
        ("¿De qué trata el manual de la lavadora?", CueStrength.WEAK, ("manual", "lavadora")),
        ("¿Qué contiene el manual de la lavadora?", CueStrength.WEAK, ("manual", "lavadora")),
        ("¿Qué contiene mi receta del pan?", CueStrength.STRONG, ("receta", "pan")),
        (
            "Iroko, ¿qué temas trae la guía del horno, por favor?",
            CueStrength.WEAK,
            ("guia", "horno"),
        ),
    ],
)
def test_the_outline_question_names_its_document_and_asks_for_no_sentence(
    message: str, strength: CueStrength, named: tuple[str, ...]
) -> None:
    """Plan 0092 Task 14 (Q12): a closed list of outline questions (ADR 0043 decision 5)."""
    cue = classify_document_cue(message)

    assert cue is not None
    assert cue.outline
    assert (cue.strength, cue.named, cue.query, cue.specific) == (
        strength,
        named,
        "",
        frozenset(),
    )


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué temas trae la televisión hoy?",
        "¿Qué temas trae el manual?",
        "¿Qué contiene el manual de la lavadora sobre el filtro?",
        "¿Qué contiene el manual de la lavadora para el filtro?",
        "¿De qué trata el manual de la lavadora cuando se atasca?",
        "¿De qué trata la película?",
        "¿Qué contiene esta caja?",
        "El manual de la lavadora trae muchos temas.",
    ],
)
def test_a_question_that_is_not_an_outline_question_never_triggers_the_outline(
    message: str,
) -> None:
    cue = classify_document_cue(message)

    assert cue is None or not cue.outline


def test_the_ordinary_cue_is_no_outline_cue() -> None:
    cue = classify_document_cue("¿Qué dice el manual de la lavadora sobre el filtro?")

    assert cue is not None
    assert not cue.outline


def test_an_outline_question_resolves_to_the_document_need() -> None:
    resolution = resolve_information_need(
        "¿Qué temas trae el manual de la lavadora?", documents=True
    )

    assert resolution.need is InformationNeed.DOCUMENT


def test_the_named_document_s_words_are_not_specific() -> None:
    cue = classify_document_cue("¿Qué dice la guía de Santiago sobre el error E21?")

    assert cue is not None
    assert cue.specific == frozenset({"e21"})


@pytest.mark.parametrize(
    "message, named, query, specific",
    [
        (
            "Según mis documentos, ¿qué dice el manual del horno sobre el vidrio de la puerta?",
            ("manual", "horno"),
            "el vidrio de la puerta",
            frozenset(),
        ),
        (
            "Según mis documentos, ¿qué dice el informe de alta de Canario Dos sobre la pierna?",
            ("informe", "alta", "canario", "dos"),
            "la pierna",
            frozenset(),
        ),
        (
            "Según mis documentos, ¿qué dice mi receta de las lentejas sobre la sal del E21?",
            ("receta", "lentejas"),
            "la sal del e21",
            frozenset({"e21"}),
        ),
    ],
)
def test_the_framing_phrase_still_extracts_the_type_and_name(
    message: str, named: tuple[str, ...], query: str, specific: frozenset[str]
) -> None:
    """Plan 0092 Task 13 (ADR 0043 decision 5): «según mis documentos, ¿qué dice el {tipo} de
    {nombre} sobre …?» names its document, so the title step scopes the search."""
    cue = classify_document_cue(message)

    assert cue is not None
    assert cue.strength is CueStrength.STRONG
    assert (cue.named, cue.query, cue.specific) == (named, query, specific)


@pytest.mark.parametrize(
    "message, outline, named",
    [
        (
            "¿Qué temas trae la epicrisis de la clínica canaria?",
            True,
            ("epicrisis", "clinica", "canaria"),
        ),
        (
            "¿Qué dice la epicrisis de la clínica canaria sobre el reposo?",
            False,
            ("epicrisis", "clinica", "canaria"),
        ),
    ],
)
def test_an_epicrisis_is_a_listed_type(message: str, outline: bool, named: tuple[str, ...]) -> None:
    """Plan 0092 Task 18 (hardware): the owner asked about «la epicrisis» of a stored file and
    the cue did not fire, because «epicrisis» was no listed type."""
    cue = classify_document_cue(message)

    assert cue is not None
    assert (cue.outline, cue.named) == (outline, named)


def test_a_framed_name_with_no_listed_type_leaves_its_specific_words_to_the_title_match() -> None:
    # «audio» is no listed type: the cue names nothing, and «WhatsApp» (capitalized) stays a
    # specific word that the search matches against the stored titles (P3).
    cue = classify_document_cue(
        "Según mis documentos, ¿qué dice el audio de WhatsApp del taller sobre la reparación?"
    )

    assert cue is not None
    assert cue.strength is CueStrength.STRONG
    assert cue.named == ()
    assert cue.specific == frozenset({"whatsapp"})
    assert "reparacion" in cue.query


def test_a_framing_phrase_with_nothing_to_ask_after_the_name_keeps_the_plain_cue() -> None:
    cue = classify_document_cue("Según mis documentos, ¿qué dice el manual del horno?")

    assert cue is not None
    assert cue.named == ()
    assert "manual" in cue.query


def test_with_documents_off_every_resolution_is_today_s() -> None:
    message = "¿Qué dice el manual de la lavadora sobre el filtro?"

    assert (
        resolve_information_need(message, recall=True).need is InformationNeed.GENERIC_CONVERSATION
    )
    assert (
        resolve_information_need(message, recall=True, documents=True).need
        is InformationNeed.DOCUMENT
    )


def test_a_document_cue_comes_before_a_recall_cue_and_after_a_stated_secret() -> None:
    assert (
        resolve_information_need(
            "Según mis documentos, ¿qué te conté ayer?", recall=True, documents=True
        ).need
        is InformationNeed.DOCUMENT
    )
    assert (
        resolve_information_need(
            "Según mis documentos, mi clave es 4821", secrets=True, documents=True
        ).need
        is InformationNeed.SECRET_VALUE
    )


@pytest.mark.parametrize(
    "message",
    [
        "Iroko, le esto",
        "lee lo que tengo",
        "oye, lee este papel",
        "lee esta pantalla por favor",
    ],
)
def test_the_clearer_camera_reading_phrases_are_reading_requests(message: str) -> None:
    """Plan 0089 D-10: the observed STT variant «le esto» and three «lee» shapes."""
    assert is_reading_request(message)


@pytest.mark.parametrize(
    "message",
    [
        "dile esto a mi hermano",
        "le esto lo otro mañana",
        "lee este papel mañana en la oficina",
    ],
)
def test_the_clearer_camera_reading_traps_are_no_reading_request(message: str) -> None:
    """The reading stays anchored on the whole utterance: a longer sentence is no reading."""
    assert not is_reading_request(message)


def _picked(message: str) -> DocumentCue:
    cue = classify_document_cue(message)
    assert cue is not None
    return cue


@pytest.mark.parametrize(
    "message, number",
    [
        ("¿Qué dice el informe canario 2 sobre el filtro?", 2),
        ("¿Qué dice el informe canario número 2 sobre el filtro?", 2),
        ("¿Qué dice el informe canario dos sobre el filtro?", 2),
        ("¿Qué dice mi informe de canario 3 sobre el filtro?", 3),
        ("¿Qué dice la epicrisis 2 sobre el filtro?", 2),
        ("¿Qué dice el manual de la lavadora 2019 sobre el filtro?", 2019),
    ],
)
def test_a_trailing_number_of_the_name_picks_a_title(message: str, number: int) -> None:
    """Plan 0093 Task 11 (D-25): the number is a picker, never a question word."""
    cue = _picked(message)

    assert cue.named_number == number
    assert cue.named_date is None
    assert cue.query == "el filtro"
    assert cue.specific == frozenset()
    assert "2" not in cue.named
    assert "numero" not in cue.named


def test_the_number_leaves_the_named_words_clean() -> None:
    assert _picked("¿Qué dice el informe canario 2 sobre el filtro?").named == (
        "informe",
        "canario",
    )
    assert _picked("¿Qué dice la epicrisis 2 sobre el filtro?").named == ("epicrisis",)


@pytest.mark.parametrize(
    "message, named, day",
    [
        (
            "¿Qué dice el informe canario del 3 de marzo sobre el filtro?",
            ("informe", "canario"),
            NamedDate(3, 3, None),
        ),
        (
            "¿Qué dice la epicrisis del 3 de marzo sobre el filtro?",
            ("epicrisis",),
            NamedDate(3, 3, None),
        ),
        (
            "¿Qué dice el informe canario del 3 de marzo de 2026 sobre el filtro?",
            ("informe", "canario"),
            NamedDate(3, 3, 2026),
        ),
        (
            "¿Qué dice mi informe de canario del 15 de enero sobre el filtro?",
            ("informe", "canario"),
            NamedDate(15, 1, None),
        ),
    ],
)
def test_a_date_of_the_name_picks_a_title(
    message: str, named: tuple[str, ...], day: NamedDate
) -> None:
    cue = _picked(message)

    assert cue.named_date == day
    assert cue.named_number is None
    assert cue.named == named
    assert cue.query == "el filtro"
    assert cue.specific == frozenset()


def test_an_impossible_date_is_no_date() -> None:
    cue = _picked("¿Qué dice el informe canario del 31 de febrero sobre el filtro?")

    assert cue.named_date is None


def test_a_name_with_no_de_is_a_cue_only_when_sobre_closes_it() -> None:
    cue = _picked("¿Qué dice el informe canario sobre la pierna?")

    assert (cue.named, cue.query) == (("informe", "canario"), "la pierna")
    assert cue.named_number is None
    assert cue.named_date is None
    assert classify_document_cue("¿Qué dice el informe canario?") is None


def test_the_framing_phrase_picks_by_number_too() -> None:
    cue = _picked("Según mis documentos, ¿qué dice el informe canario 2 sobre la pierna?")

    assert cue.strength is CueStrength.STRONG
    assert (cue.named, cue.named_number, cue.query) == (("informe", "canario"), 2, "la pierna")


def test_an_outline_question_picks_by_number_or_date_too() -> None:
    by_number = _picked("¿Qué temas trae el informe canario 2?")
    by_date = _picked("¿Qué temas trae el informe canario del 3 de marzo?")

    assert by_number.outline
    assert (by_number.named, by_number.named_number) == (("informe", "canario"), 2)
    assert (by_date.named, by_date.named_date) == (("informe", "canario"), NamedDate(3, 3, None))


def test_a_date_matches_the_stored_day_or_the_title_that_holds_it() -> None:
    said = NamedDate(3, 3, None)
    with_year = NamedDate(3, 3, 2026)

    assert said.picks(date(2026, 3, 3), "Informe canario")
    assert said.picks(date(2025, 3, 3), "Informe canario")
    assert not said.picks(date(2026, 3, 4), "Informe canario")
    assert with_year.picks(date(2026, 3, 3), "Informe canario")
    assert not with_year.picks(date(2025, 3, 3), "Informe canario")
    assert said.picks(None, "Informe canario, 3 de marzo de 2026")
    assert not with_year.picks(None, "Informe canario, 3 de marzo de 2025")
    assert not said.picks(None, "Informe canario")


@pytest.mark.parametrize(
    "said, expected",
    [
        ("del primero de marzo", NamedDate(1, 3)),
        ("del 1.º de marzo de 2026", NamedDate(1, 3, 2026)),
        ("del 1º de marzo", NamedDate(1, 3)),
        ("del 3/3/2026", NamedDate(3, 3, 2026)),
        ("del 03-03-2026", NamedDate(3, 3, 2026)),
    ],
)
def test_the_other_ways_of_saying_a_date_pick_too(said: str, expected: NamedDate) -> None:
    cue = classify_document_cue(f"¿Qué dice la epicrisis canaria {said} sobre la dosis?")
    assert cue is not None
    assert (cue.named, cue.named_date, cue.named_number) == (
        ("epicrisis", "canaria"),
        expected,
        None,
    )


def test_a_sentence_about_a_letter_is_no_name_without_de() -> None:
    assert classify_document_cue("¿Qué dice mi carta que llegó ayer sobre el seguro?") is None


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué documentos tienes?",
        "¿Qué documentos tengo?",
        "¿Qué papeles míos tienes?",
        "¿Qué papeles tengo guardados?",
        "Iroko, ¿qué documentos tienes guardados de mí?",
        "Oye, a ver, ¿qué documentos míos tienes, por favor?",
        "Qué documentos tienes",
    ],
)
def test_the_listing_question_is_a_strong_closed_cue(message: str) -> None:
    cue = classify_document_cue(message)

    assert cue == DocumentCue(strength=CueStrength.STRONG, named=(), query="", listing=True)


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué documentos tengo que llevar al banco?",
        "¿Qué documentos tienes sobre el filtro?",
        "¿Qué documentos necesito para el pasaporte?",
        "Dime qué documentos tienes y qué dicen",
        "¿Qué documentos tienes en la lavadora?",
    ],
)
def test_a_longer_sentence_is_not_the_listing_cue(message: str) -> None:
    cue = classify_document_cue(message)

    assert cue is None or not cue.listing


def test_no_earlier_rule_takes_the_listing_question() -> None:
    """The listing question reaches the document rule even with every other rule on."""
    for message in (
        "¿Qué documentos tienes?",
        "¿Qué documentos tengo?",
        "¿Qué papeles míos tienes?",
    ):
        resolution = resolve_information_need(
            message,
            recall=True,
            sensitive=True,
            secrets=True,
            alta=True,
            occurred=True,
            changes=True,
            documents=True,
            reading=True,
        )

        assert resolution.need is InformationNeed.DOCUMENT
        assert resolution.rule_id == "document.strong.v1"


@pytest.mark.parametrize("message", ["Dime qué documentos tienes.", "¿Cuántos documentos tienes?"])
def test_the_listing_question_has_its_other_usual_openings(message: str) -> None:
    cue = classify_document_cue(message)
    assert cue is not None
    assert cue.listing


# --- the follow-up: no document named, the slot's document read (Plan 0093 Task 13, D-27) ---------


@pytest.mark.parametrize(
    "message, query",
    [
        ("¿Y qué dice el informe sobre la dosis?", "la dosis"),
        ("¿Y qué dice la receta acerca de la dosis?", "la dosis"),
        ("¿Y qué dice ahí sobre el horario?", "el horario"),
        ("Y qué dice eso sobre el horario", "el horario"),
        ("Oye Iroko, ¿y qué más dice sobre la dosis?", "la dosis"),
        ("¿Y qué más dice acerca del horario, por favor?", "horario"),
    ],
)
def test_the_three_follow_up_forms_are_weak_cues_that_name_no_document(
    message: str, query: str
) -> None:
    cue = classify_document_cue(message)

    assert cue is not None
    assert (cue.followup, cue.strength, cue.named, cue.query) == (
        True,
        CueStrength.WEAK,
        (),
        query,
    )


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué dice el informe sobre la dosis?",  # no leading «y»: not a follow-up form
        "¿Y sobre la dosis?",  # the bare form is D-27 (b), not built
        "¿Y qué dice sobre la dosis?",
        "¿Y qué dice el informe canario sobre la dosis?",  # a name: an ordinary named cue
        "¿Y qué dice el informe?",  # nothing to look for
        "¿Y qué más dice sobre eso?",
        "Y qué dice la gente sobre la dosis",
        "Mi vecino dijo y qué dice ahí sobre la dosis de ayer en la feria",
    ],
)
def test_other_sentences_are_no_follow_up(message: str) -> None:
    cue = classify_document_cue(message)

    assert cue is None or not cue.followup


def test_a_follow_up_resolves_to_the_document_need_only_with_documents_on() -> None:
    message = "¿Y qué dice el informe sobre la dosis?"

    on = resolve_information_need(message, documents=True)
    off = resolve_information_need(message)

    assert on.need is InformationNeed.DOCUMENT
    assert off.need is InformationNeed.GENERIC_CONVERSATION


# --- a question with no cue (Plan 0096, ADR 0044 decision 1) ------------------------------------


def test_a_question_with_no_cue_builds_the_uncued_cue() -> None:
    cue = uncued_cue("Oye Iroko, ¿para qué sirve el losartán?")

    assert cue is not None
    assert cue.uncued
    assert cue.strength is CueStrength.WEAK
    assert cue.named == ()
    assert "losartan" in cue.query
    assert "iroko" not in cue.query


@pytest.mark.parametrize(
    "message",
    [
        "Para qué sirve el losartán.",
        "Cuánto dura el losartán.",
        "Dime cada cuánto me tomo el losartán.",
    ],
)
def test_a_question_whisper_left_without_its_mark_is_still_one(message: str) -> None:
    assert uncued_cue(message) is not None


def test_an_uncued_question_keeps_its_specific_words() -> None:
    cue = uncued_cue("¿Qué significa el código E4?")

    assert cue is not None
    assert cue.specific == frozenset({"e4"})


@pytest.mark.parametrize(
    "message",
    [
        "Cuéntame un chiste.",  # no question
        "Me tomé el losartán.",
        "No sé cómo se limpia el filtro.",
        "Cuando llegué a casa la lavadora estaba andando.",  # a story, with no mark nor accent
        "¿Cómo estás?",  # no content word
        "¿Qué tal estás hoy?",
        "¿Quién eres tú?",
        "¿Qué puedes hacer?",
        "¿Y tú?",
    ],
)
def test_a_statement_or_a_question_about_nothing_is_no_uncued_cue(message: str) -> None:
    assert uncued_cue(message) is None


def test_no_cue_of_before_is_uncued() -> None:
    cue = classify_document_cue("¿Qué dice el manual de la lavadora sobre el filtro?")

    assert cue is not None
    assert not cue.uncued


# --- more ways of asking (Plan 0096 Task 4, ADR 0044 decision 4) -----------------------------------


@pytest.mark.parametrize(
    "message, strength, named, query",
    [
        ("¿Qué dicen mis documentos sobre la garantía?", CueStrength.STRONG, (), "la garantia"),
        (
            "Oye, ¿qué dicen mis papeles acerca de la garantía?",
            CueStrength.STRONG,
            (),
            "la garantia",
        ),
        ("¿Qué dice mi documentación sobre la garantía?", CueStrength.STRONG, (), "la garantia"),
        ("¿Tengo algún documento sobre la garantía?", CueStrength.STRONG, (), "la garantia"),
        ("Iroko, ¿tengo algún papel de la garantía?", CueStrength.STRONG, (), "la garantia"),
        ("¿Tengo algún documento del seguro?", CueStrength.STRONG, (), "seguro"),
        ("¿Tengo algo sobre la garantía?", CueStrength.WEAK, (), "la garantia"),
        (
            "¿Qué me recetaron para la presión?",
            CueStrength.WEAK,
            (),
            "qué me recetaron para la presión",
        ),
        (
            "¿Qué me recetó el médico para la presión?",
            CueStrength.WEAK,
            (),
            "qué me recetó el médico para la presión",
        ),
        (
            "¿Qué dice mi examen de sangre sobre la glucosa?",
            CueStrength.STRONG,
            ("examen", "sangre"),
            "la glucosa",
        ),
    ],
)
def test_the_new_ways_of_asking_are_closed_cues(
    message: str, strength: CueStrength, named: tuple[str, ...], query: str
) -> None:
    cue = classify_document_cue(message)

    assert cue is not None
    assert (cue.strength, cue.named, cue.query, cue.uncued) == (strength, named, query, False)


@pytest.mark.parametrize(
    "message",
    [
        "¿Qué dicen los expertos sobre la garantía?",
        "¿Qué dicen mis amigos sobre la garantía?",
        "¿Tengo algún problema?",
        "¿Tengo algún problema de papel?",
        "¿Tengo algo mañana?",
        "¿Tengo algo en la cara?",
        "No sé si tengo algún papel de la garantía.",
        "¿Qué me recomiendas para la presión?",
        "¿Qué me recetaron?",
        "Ayer me recetaron algo para la presión.",
        "¿Qué dice el examinador sobre mí?",
        "¿Qué dicen mis documentos sobre eso?",
    ],
)
def test_the_near_misses_are_no_cue(message: str) -> None:
    assert classify_document_cue(message) is None


def test_the_framing_phrase_still_names_its_document_when_the_type_is_said_inside() -> None:
    cue = classify_document_cue("Según mis documentos, ¿qué dicen mis papeles sobre la garantía?")

    assert cue is not None
    assert cue.strength is CueStrength.STRONG
    assert "garantia" in cue.query


# --- the newest one of a kind (Plan 0096 Task 5, ADR 0044 decision 4) ------------------------------


@pytest.mark.parametrize(
    "message, named, query",
    [
        ("¿Cuál fue mi último examen?", ("examen",), ""),
        ("Oye, ¿cuándo fue mi último examen de sangre?", ("examen", "sangre"), ""),
        ("¿Cuál es mi última receta, por favor?", ("receta",), ""),
        ("¿Qué dice mi último examen sobre la glucosa?", ("examen",), "la glucosa"),
        (
            "¿Qué dice mi última carta del banco acerca de la cuota?",
            ("carta", "banco"),
            "la cuota",
        ),
    ],
)
def test_the_newest_of_a_kind_is_a_strong_cue(
    message: str, named: tuple[str, ...], query: str
) -> None:
    cue = classify_document_cue(message)

    assert cue is not None
    assert (cue.strength, cue.newest) == (CueStrength.STRONG, True)
    assert (cue.named, cue.query) == (named, query)


@pytest.mark.parametrize(
    "message",
    [
        "¿Cuál fue mi último trabajo?",
        "¿Qué es lo último que te dije?",
        "¿Cuándo fue la última vez que llovió?",
        "Mi último examen fue el lunes.",
        "¿Cuál fue mi último examen que reprobé?",
    ],
)
def test_the_last_of_anything_else_is_no_cue(message: str) -> None:
    assert classify_document_cue(message) is None
