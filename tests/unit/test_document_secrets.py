"""The document secret detector (Plan 0088 Task B3, D-15): a deterministic guard, canaries only."""

from __future__ import annotations

import pytest
from server.memory.document_secrets import flags_secret, flags_secret_joined

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text",
    [
        "La clave del wifi: zorro4821.",
        "contraseña = girasolazul",
        "Mi PIN es 7391.",
        "El código de acceso 55AZ9.",
        "La clave de la caja: 48213907.",
        "Tarjeta 4111 1111 1111 1111, vence pronto.",
        "Transferir a ES91 2100 0418 4502 0005 1332.",
    ],
)
def test_each_secret_shape_is_flagged(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "El técnico revisa el pin 3 del conector de la bomba.",
        "El código de error 5 indica que el agua no entra.",
        "El error E21 indica que el agua no sale.",
        "La garantía empezó en 2024 y dura dos años.",
        "Lave a 40 grados y centrifugue a 1000 vueltas.",
        "La clave está en limpiar el filtro cada semana.",
        "Control el 12/03/2021 con el médico.",
        "Llame al 22 555 0101 si tiene dudas.",
        "",
    ],
)
def test_a_manual_s_numbers_and_words_are_not_flagged(text: str) -> None:
    assert not flags_secret(text)


def test_a_card_shape_that_fails_the_check_digit_is_not_flagged() -> None:
    assert not flags_secret("Pedido 4111 1111 1111 1112 del catálogo.")


@pytest.mark.parametrize(
    "text",
    [
        "La clave del router es: Gato2024!",
        "La clave de acceso del wifi: Gato2024!",
        "PIN de la tarjeta: 4821",
        "El pin de la tarjeta de debito es 4821",
        "1234 es mi clave del portón.",
        "Clave: abcd",
        "token: abcd1234",
        "El PUK es 12345678.",
    ],
)
def test_the_review_s_secret_phrasings_are_flagged(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Código de error E-21: el agua no sale.",
        "Código de producto ABC123.",
        "Llame al servicio técnico 800123456.",
        "Teléfono de la clínica: 912345678.",
    ],
)
def test_a_manual_s_codes_and_phones_are_not_flagged(text: str) -> None:
    assert not flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Ficha 12345678, episodio 7654321.",
        "Folio clínico 123456789012345 del paciente.",
    ],
)
def test_a_record_s_long_numbers_are_not_flagged(text: str) -> None:
    """Measured on a real medical text (89 of 128 sections refused): an id is no secret."""
    assert not flags_secret(text)


def test_an_ungrouped_card_number_is_flagged_only_with_a_card_word() -> None:
    assert flags_secret("Tarjeta de crédito 4111111111111111.")
    assert not flags_secret("Número 4111111111111111 del registro.")


# --- Plan 0092 Task 12 (ADR 0043 decision 3): closed shapes that do not catch ordinary Spanish.


@pytest.mark.parametrize(
    "text",
    [
        "Es clave mantener la dosis de 500mg cada 8 horas.",
        "Un punto clave del informe de 2024.",
        "La palabra clave del capítulo 1200.",
        "El Código Civil, artículo 1545.",
        "El Código Sanitario de 1968.",
        "El Código del Trabajo de 1994 fija la jornada.",
        "Código de error 4021.",
        "Código de producto 12345.",
        "Código postal 8320000.",
        "Código de barras 7801234567890.",
        "El código, según el artículo 1545, no cambia.",
        "Conecta el pin GPIO17 al sensor.",
        "El token de sesión expira cada 3600 segundos.",
        "MODELO WM12 INSTRUCCIONES DE USO",
        "Es clave: mantener la dosis de 500mg.",
    ],
)
def test_ordinary_spanish_with_a_secret_word_or_a_number_is_not_flagged(text: str) -> None:
    assert not flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "PIN por defecto: 0000",
        "la clave del wifi es Zorro4821",
        "Clave de acceso: Zorro4821",
        "Clave wifi: Zorro4821",
        "Aviso del banco. Clave del portal: zorro4821.",
        "Clave del portal es zorro4821.",
        "Tus claves: abcd1234",
        "El código de la caja 4821 abre el cajón.",
        "Token = abcd1234",
        "4821 es tu PIN",
    ],
)
def test_a_secret_in_a_closed_shape_is_flagged(text: str) -> None:
    assert flags_secret(text)


# --- Plan 0092 Task 12, fix round 1 (security review) -----------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        # A label word between «clave» and the «:» (the commonest way a household note says it).
        "Clave Netflix: Zorro4821",
        "Clave Gmail: abc12345",
        "Clave nueva: Zorro4821",
        "Clave temporal: 4821",
        "Clave del portal web: Zorro4821",
        "Clave sitio: Zorro4821",
        # A qualified «código» followed by a labelled value that is no plain number.
        "Código de producto: Zorro4821",
        "El código de error: ERR4821X",
        # An arrow or a dash as the separator after a secret word.
        "Clave → Zorro4821",  # an arrow
        "Clave – Zorro4821",  # noqa: RUF001 - an en dash
        "Clave — Zorro4821",  # an em dash
        "PIN → 4821",
        "Token — abcd1234",
    ],
)
def test_a_labelled_secret_with_any_label_or_separator_is_flagged(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Un factor clave para el éxito: 2024 ventas.",
        "Idea clave: tomar 500mg.",
        "Es clave: mantener la dosis de 500mg.",
        "Código de producto: 12345.",
        "Código postal: 8320000.",
        "Código de error: 4021.",
    ],
)
def test_a_key_idea_or_a_numbered_code_with_a_colon_is_not_flagged(text: str) -> None:
    assert not flags_secret(text)


def test_a_question_key_with_a_colon_is_a_fail_closed_false_positive() -> None:
    """Accepted by the controller: a section dropped is safe; a code let through is not."""
    assert flags_secret("Pregunta clave del examen: 1200 puntos.")


# --- Plan 0092 Task 12, fix round 2: an ASCII separator and a long label -----------------------


@pytest.mark.parametrize(
    "text",
    [
        "Clave Netflix - Zorro4821",
        "Clave Netflix -> Zorro4821",
        "Clave Netflix => Zorro4821",
        "Clave Netflix | Zorro4821",
        "Código de producto - Zorro4821",
        "Clave de mi cuenta de Netflix: Zorro4821",
        "Clave para entrar a Netflix: Zorro4821",
        "Clave del portal web nuevo: Zorro4821",
    ],
)
def test_a_label_with_a_spaced_hyphen_arrow_or_bar_or_a_long_label_is_flagged(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Paso 1 - conecte el cable de 220 V.",
        "Rango 1000 - 2000 rpm.",
        "Rango 1000-2000 rpm.",
        "El error E-21 indica que el agua no sale.",
        "Un factor clave para el éxito: 2024 ventas.",
        "Este es un paso clave para el horno: 220 grados.",
        "Conecte a 220-V el equipo.",
    ],
)
def test_a_hyphen_inside_a_word_or_a_number_range_is_no_separator(text: str) -> None:
    assert not flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Una pieza clave del motor - modelo WM12.",
        "Pieza clave — modelo WM12.",
        "La clave del éxito es la constancia, no 2024.",
    ],
)
def test_these_fail_closed_false_positives_are_accepted(text: str) -> None:
    """A section dropped is safe; a code let through is not (controller ruling, round 2)."""
    assert flags_secret(text)


def test_a_valid_iban_is_flagged_and_one_with_a_wrong_check_digit_is_not() -> None:
    # The documentation sample of the IBAN standard (Germany), and the same with a wrong last digit.
    assert flags_secret("Transferir a DE89 3704 0044 0532 0130 00 hoy.")
    assert flags_secret("Transferir a DE89370400440532013000.")
    assert not flags_secret("Transferir a DE89 3704 0044 0532 0130 02 hoy.")


def test_an_iban_followed_by_capital_words_is_still_flagged() -> None:
    assert flags_secret("IBAN DE89 3704 0044 0532 0130 00 PARA PAGOS")


def test_an_iban_shape_needs_an_iso_country_code() -> None:
    # «ZZ» is no country (and «WM» of a model name neither).
    assert not flags_secret("Pieza ZZ12 ABCD EFGH IJKL.")


def test_a_pin_needs_a_value_of_digits_only() -> None:
    assert not flags_secret("PIN: abcd")
    assert flags_secret("PIN: 1234")


@pytest.mark.parametrize(
    "pieces",
    [
        ["Transferir a DE89 3704 0044", "0532 0130 00 hoy."],  # an IBAN cut between two pieces
        ["La clave del wifi:", "zorro4821"],  # a label and its value in two pieces
        ["Mi PIN es", "7391."],
        ["Mi PIN es 7391."],  # one piece is read whole, as `flags_secret` does
    ],
)
def test_pieces_that_hold_a_secret_only_when_read_together_are_flagged(pieces: list[str]) -> None:
    assert flags_secret_joined(pieces)


@pytest.mark.parametrize(
    "pieces",
    [["El filtro", "se limpia cada semana."], ["Lave a 40 grados"], [""], []],
)
def test_pieces_with_no_secret_together_are_not_flagged(pieces: list[str]) -> None:
    assert not flags_secret_joined(pieces)


def test_the_pieces_are_read_joined_by_a_space_and_by_a_line_break(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two joins a code can hide behind: the cutter's space and a page's or paragraph's break."""
    seen: list[str] = []

    def record(text: str) -> bool:
        seen.append(text)
        return False

    monkeypatch.setattr("server.memory.document_secrets.flags_secret", record)

    assert not flags_secret_joined(["uno", "dos"])
    assert seen == ["uno dos", "uno\ndos"]


def test_a_token_needs_a_separator_before_its_value() -> None:
    assert not flags_secret("El token abcd1234 vence pronto.")
    assert flags_secret("token: abcd1234")


def test_trimming_words_off_a_flagging_sentence_eventually_stops_it_flagging() -> None:
    """The report trims a sentence around a code: the detector's reach is local (Task 11)."""
    sentence = "Para entrar usa la clave del wifi que es Zorro4821 siempre"
    assert flags_secret(sentence)
    assert not flags_secret("Para entrar usa la clave del wifi")
    assert not flags_secret("Zorro4821 siempre")


def test_a_value_far_after_a_secret_word_is_not_reached() -> None:
    """Reach stays bounded (eight words ahead), and far under 200 characters of ordinary words."""
    filler = " ".join(["casa"] * 9)
    assert not flags_secret(f"La clave {filler} Zorro4821")


# --- Plan 0092 final review, round 3 (R2): the word before «clave» never crosses a line break ----


@pytest.mark.parametrize(
    "text",
    [
        "Nota\nClave del wifi: Zorro4821",
        "Nota.\nClave del wifi: Zorro4821",
        "Dato\nClave del router: Zorro4821",
        "Paso\nClave de acceso: Zorro4821",
        "Nota. Clave del wifi: Zorro4821",
        "Nota clave del wifi: Zorro4821",  # the opened shape «clave del X» wins over the exemption
    ],
)
def test_a_label_word_on_the_line_above_does_not_exempt_a_clave_with_its_value(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Te dejo mi\nclave 4821",
        "Usa la\nclave Zorro4821",
        "Anoté tu\nclave: Zorro4821",
    ],
)
def test_an_article_on_the_line_above_still_makes_clave_a_noun(text: str) -> None:
    # A line break is a wrap inside the sentence here: it ends only the exemption, never the article.
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "La adherencia es un factor\nclave: tomar la dosis a la misma hora ayuda.",
        "Un punto\nclave: revise la dosis cada 8 horas.",
        "Un dato\nclave: en 2024 bajó el consumo.",
    ],
)
def test_an_idiom_wrapped_before_clave_is_not_a_secret(text: str) -> None:
    # The exempt word ends its line but is not alone on it: the line break is a wrap.
    assert not flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Dato\nClave: Zorro4821",
        "## Nota\nClave: Zorro4821",
        "- Dato\nClave: Zorro4821",
        "* Nota\nClave: Zorro4821",
        "1. Dato\nClave: Zorro4821",
        "Es un dato. Clave: Zorro4821",
        "Revise este dato.\nClave: Zorro4821",
    ],
)
def test_an_exempt_word_alone_or_ending_a_sentence_does_not_exempt_clave(text: str) -> None:
    assert flags_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "Nota clave: tomar 500mg.",
        "La palabra clave del capítulo 1200.",
        "Nota\nIdea clave: tomar 500mg.",
        "Un punto clave del informe de 2024.",
    ],
)
def test_the_exemption_still_holds_on_the_same_line_and_sentence(text: str) -> None:
    assert not flags_secret(text)
