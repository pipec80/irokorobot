"""The lexical fold: one canonical key for doses and intervals (Plan 0092 Task 9, E2).

Invented canary sentences only.
"""

from __future__ import annotations

import pytest
from server.memory.document_lexical import fold_lexical, unit_keys

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text", ["500 mg", "500mg", "500 MG", "quinientos miligramos", "Quinientos  miligramos"]
)
def test_a_dose_has_one_key(text: str) -> None:
    assert fold_lexical(text) == "500 mg"


@pytest.mark.parametrize(
    "text", ["c/8 h", "c/8h", "cada 8 horas", "cada ocho horas", "cada 8h", "c 8 h"]
)
def test_an_interval_has_one_key(text: str) -> None:
    assert fold_lexical(text) == "cada 8 h"


def test_the_fold_keeps_the_text_around_the_quantity() -> None:
    text = "Tome Canarina quinientos miligramos c/8 h con agua."
    assert fold_lexical(text) == "Tome Canarina 500 mg cada 8 h con agua."


@pytest.mark.parametrize(
    "text, expected",
    [
        ("veintiún gramos", "21 g"),
        ("treinta y cinco minutos", "35 min"),
        ("ciento cincuenta y cinco mililitros", "155 ml"),
        ("doscientos litros", "200 l"),
        ("cien kilos", "100 kg"),
        ("novecientos noventa y nueve gramos", "999 g"),
        ("dieciséis horas", "16 h"),
        ("2 kilogramos", "2 kg"),
        ("250 µg", "250 mcg"),
        ("0,5 g", "0,5 g"),
    ],
)
def test_the_number_words_and_the_units_are_a_closed_dictionary(text: str, expected: str) -> None:
    assert fold_lexical(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("cinco kilómetros", "5 km"),
        ("cinco kilometros", "5 km"),
        ("5 KM", "5 km"),
        ("un kilómetro", "1 km"),
        ("cuarenta grados Celsius", "40 °C"),
        ("un grado Celsius", "1 °C"),
        ("40 °C", "40 °C"),
        ("40°c", "40 °C"),
        ("veinte mcg", "20 mcg"),
        ("veinte microgramos", "20 mcg"),
        ("3 gr", "3 g"),
    ],
)
def test_every_unit_the_voice_speaks_has_the_key_of_its_written_form(
    text: str, expected: str
) -> None:
    """The voice and the fold read one table (Plan 0092 review fix)."""
    assert fold_lexical(text) == expected


def test_a_spoken_kilometer_and_a_written_one_are_the_same_key() -> None:
    assert fold_lexical("cinco kilómetros") == fold_lexical("5 km")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("cuántos kilómetros", ("km",)),
        ("a cuántos grados Celsius", ("°C",)),
        ("cuántos grados", ()),
        ("cuántos microgramos", ("mcg",)),
    ],
)
def test_the_unit_keys_know_the_whole_table(text: str, expected: tuple[str, ...]) -> None:
    assert unit_keys(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "ocho hijos",
        "quinientos canarios",
        "8 hijos",
        "mil miligramos",
        "la bateria tarda cuatro",
        "",
        "plain words only",
    ],
)
def test_what_is_not_a_quantity_with_a_known_unit_is_left_alone(text: str) -> None:
    assert fold_lexical(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "tres mil quinientos gramos",
        "dos mil quinientos miligramos",
        "mil quinientos ml",
        "veinte y cinco gramos",
        "3 mil quinientos gramos",
        "cien cinco gramos",
    ],
)
def test_a_number_is_never_half_folded(text: str) -> None:
    assert fold_lexical(text) == text


@pytest.mark.parametrize(
    "text, expected",
    [
        ("c/30 min", "cada 30 min"),
        ("c/ocho horas", "cada 8 h"),
        ("Cada 12h", "Cada 12 h"),
        ("c 4 horas", "cada 4 h"),
    ],
)
def test_c_slash_is_cada_only_before_a_time_quantity(text: str, expected: str) -> None:
    assert fold_lexical(text) == expected


@pytest.mark.parametrize(
    "text", ["c/5 hojas", "Calle C/12 Madrid", "vitamina c 8 tabletas", "c/3 g de sal"]
)
def test_c_slash_before_anything_else_is_not_rewritten(text: str) -> None:
    folded = fold_lexical(text)
    assert "cada" not in folded


@pytest.mark.parametrize(
    "text, expected",
    [
        ("cuántos minutos", ("min",)),
        ("cuántas horas y cuántos litros", ("h", "l")),
        ("miligramos de gramos", ("mg", "g")),
        ("minutos minutos", ("min",)),
        ("500 mg y 10 min", ()),
        ("la hora", ("h",)),
        ("", ()),
    ],
)
def test_the_unit_keys_of_a_question_are_the_short_forms_of_its_unit_words(
    text: str, expected: tuple[str, ...]
) -> None:
    assert unit_keys(text) == expected


def test_the_fold_is_idempotent() -> None:
    once = fold_lexical("quinientos miligramos c/8h y 2 horas")
    assert fold_lexical(once) == once
