"""Plan 0092 Task 14 (ADR 0043 decision 5, «spoken as meant»): the closed dictionary that renders
units and abbreviations in words before the voice. Invented canaries only."""

from __future__ import annotations

import pytest
from server.memory.spoken_units import number_words, render_spoken

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "number, words",
    [
        (0, "cero"),
        (1, "un"),
        (8, "ocho"),
        (12, "doce"),
        (16, "dieciséis"),
        (21, "veintiún"),
        (22, "veintidós"),
        (31, "treinta y un"),
        (45, "cuarenta y cinco"),
        (100, "cien"),
        (101, "ciento un"),
        (500, "quinientos"),
        (999, "novecientos noventa y nueve"),
        (1000, "mil"),
        (2000, "dos mil"),
        (21000, "veintiún mil"),
        (12345, "doce mil trescientos cuarenta y cinco"),
        (200000, "doscientos mil"),
        (999999, "novecientos noventa y nueve mil novecientos noventa y nueve"),
    ],
)
def test_numbers_in_spanish_words(number: int, words: str) -> None:
    assert number_words(number) == words


@pytest.mark.parametrize(
    "number, words",
    [
        (1, "uno"),
        (21, "veintiuno"),
        (31, "treinta y uno"),
        (101, "ciento uno"),
        (2, "dos"),
        (21000, "veintiún mil"),
        (21001, "veintiún mil uno"),
    ],
)
def test_a_number_with_no_noun_after_it_ends_in_uno(number: int, words: str) -> None:
    assert number_words(number, bare=True) == words


def test_the_feminine_agrees_in_the_one_and_the_hundreds() -> None:
    assert number_words(1, feminine=True) == "una"
    assert number_words(21, feminine=True) == "veintiuna"
    assert number_words(200, feminine=True) == "doscientas"
    assert number_words(101, feminine=True) == "ciento una"


@pytest.mark.parametrize("number", [-1, 1_000_000])
def test_a_number_outside_the_limit_is_refused(number: int) -> None:
    with pytest.raises(ValueError, match="outside"):
        number_words(number)


@pytest.mark.parametrize(
    "written, spoken",
    [
        (
            "Tome 500 mg c/8 h VO",
            "Tome quinientos miligramos cada ocho horas por vía oral",
        ),
        (
            "Total a pagar: $12.345",
            "Total a pagar: doce mil trescientos cuarenta y cinco pesos",
        ),
        ("Total a pagar: $12.345.", "Total a pagar: doce mil trescientos cuarenta y cinco pesos."),
        ("Cuesta $1", "Cuesta un peso"),
        ("Cuesta $ 800", "Cuesta ochocientos pesos"),
        ("Aplique 1 ml IM", "Aplique un mililitro por vía intramuscular"),
        (
            "Pase 250 ml IV c/12 h",
            "Pase doscientos cincuenta mililitros por vía intravenosa cada doce horas",
        ),
        ("Tome 500mg c/24h", "Tome quinientos miligramos cada veinticuatro horas"),
        ("Tome c/1 h", "Tome cada hora"),
        ("Pese 2 kg y 30 g", "Pese dos kilogramos y treinta gramos"),
        ("Espere 1 h o 21 h", "Espere una hora o veintiuna horas"),
        ("Hierva 15 min", "Hierva quince minutos"),
        ("Beba 2 l", "Beba dos litros"),
        ("Camine 5 km", "Camine cinco kilómetros"),
        ("Hasta 40 °C", "Hasta cuarenta grados Celsius"),
        ("A 1°C", "A un grado Celsius"),
        ("Son 2 horas 500 mg", "Son 2 horas quinientos miligramos"),
    ],
)
def test_units_and_abbreviations_are_spoken_in_words(written: str, spoken: str) -> None:
    assert render_spoken(written) == spoken


@pytest.mark.parametrize(
    "text",
    [
        "Tomo IV de la colección",
        "Capítulo IV, página 3",
        "Total: $1.234.567",
        "Dosis de 2,5 mg",
        "Mide 1.5 mg",
        "Llame al 800 123 456",
        "A las 12:30 h",
        "Según el manual, página 3: gire el filtro.",
        "El 5 gato",
        "10 hojas",
        "",
    ],
)
def test_what_the_dictionary_does_not_cover_is_left_as_written(text: str) -> None:
    assert render_spoken(text) == text


_MINUS = "\N{MINUS SIGN}"
_EN_DASH = "\N{EN DASH}"
_TIMES = "\N{MULTIPLICATION SIGN}"


@pytest.mark.parametrize(
    "text",
    [
        # I1: a sign must never be lost, so a signed number is left whole.
        "Conserve a -18 °C",
        "Conserve entre -5 °C y 40 °C",
        "Entre 5 y -10 °C",
        f"Conserve a {_MINUS}18 °C",
        f"Conserve a {_EN_DASH}18 °C",
        "Suba a +5 °C",
        "Tome -2 mg",
        f"Saldo {_MINUS}$5.000",
        "Saldo -$5.000",
        # I2: only a bare «$» is a peso; a currency code on either side means another currency.
        "Cuesta US$ 5",
        "Cuesta US$5",
        "Cuesta CLP$5.000",
        "Cuesta $5 USD",
        "Cuesta $5.000 CLP",
        "Cuesta $10 UF",
        # I3: a number grouped by a space is not two numbers.
        "Tome 20 000 g",
        "Tome 1 000 mg",
        "Tome 12 345 mg",
        "Tome 999 999 g",
        f"Tome 12{chr(0xA0)}345 mg",
        # I4: ranges, ratios, fractions and products are left whole.
        "Tome 8-10 h",
        "Tome 8-10 mg",
        f"Tome 8{_EN_DASH}10 mg",
        "Tome 8 - 10 mg",
        "Tome c/8-12 h",
        "Tome 1/2 g",
        "Tome 1 / 2 g",
        "Tome 500 mg/5 ml",
        "Tome 50 mg/kg",
        "Corre a 5 km/h",
        "Mezcle 4 g/l",
        f"Tome 2{_TIMES}500 mg",
        "Tome 2x500 mg",
        "Tome 2 x 500 mg",
        "Entre $5-$10",
        "Desde 1,5 y 2 mg",
        # N1: a range that repeats its unit is not half converted either.
        "Tome 8 h-10 h",
        f"Tome 8 h{_EN_DASH}10 h",
        "Tome 1 mg-2 mg",
        "Tome 5 mg - 10 mg",
        f"Tome 5 mg{_EN_DASH}$10",
        # N1: a pair with a part that cannot be rendered is left whole, not half converted.
        "Tome 500 mg y 1 g/día",
        "Tome 2 y 3 mg/kg",
        "Corre 5 y 6 km/h",
    ],
)
def test_an_expression_that_could_change_meaning_is_left_whole(text: str) -> None:
    """When in doubt the whole expression stays as written (controller ruling, Plan 0092)."""
    assert render_spoken(text) == text


@pytest.mark.parametrize(
    "written, spoken",
    [
        ("Entre 8 y 10 h", "Entre ocho y diez horas"),
        ("Tome 1 o 2 h", "Tome una o dos horas"),
        ("De 100 a 200 mg", "De cien a doscientos miligramos"),
        ("Pese 2 kg y 30 g", "Pese dos kilogramos y treinta gramos"),
        # N2: a lead with no noun right after it takes the noun-less «uno».
        ("Tome 1 y 2 mg", "Tome uno y dos miligramos"),
        ("Tome 1 a 2 mg", "Tome uno a dos miligramos"),
        ("Tome 21 y 22 g", "Tome veintiuno y veintidós gramos"),
        ("Tome 31 o 32 g", "Tome treinta y uno o treinta y dos gramos"),
        ("Tome 101 a 102 mg", "Tome ciento uno a ciento dos miligramos"),
        ("Tome 21000 a 22000 mg", "Tome veintiún mil a veintidós mil miligramos"),
        ("Tome 1 mg y 2 mg", "Tome un miligramo y dos miligramos"),
        ("Tome c/ 8 h", "Tome cada ocho horas"),
        (f"Tome c/{chr(0xA0)}8 h", "Tome cada ocho horas"),
        ("Total a pagar: $12.345.", "Total a pagar: doce mil trescientos cuarenta y cinco pesos."),
    ],
)
def test_the_forms_that_keep_their_meaning_are_still_spoken(written: str, spoken: str) -> None:
    assert render_spoken(written) == spoken


def test_a_no_break_space_between_the_number_and_the_unit_is_read_too() -> None:
    nbsp = chr(0xA0)

    assert render_spoken(f"Tome 500{nbsp}mg") == "Tome quinientos miligramos"
    assert render_spoken(f"Cuesta ${nbsp}800") == "Cuesta ochocientos pesos"


def test_the_route_abbreviation_needs_a_dose_before_it() -> None:
    assert render_spoken("Vía VO") == "Vía VO"
    assert render_spoken("Tome 3 ml VO") == "Tome tres mililitros por vía oral"
