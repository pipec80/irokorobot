"""The section language by a closed stop-word ratio (Plan 0092 Task 9, ADR 0043 decision 2).

Invented canary sentences only.
"""

from __future__ import annotations

import pytest
from server.memory.document_language import detect_language

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Vacíe el depósito de polvo cuando esté lleno y limpie los filtros.", "es"),
        ("Empty the dust bin when it is full and clean the filters of the unit.", "en"),
        ("Esvazie o depósito de pó quando estiver cheio e limpe os filtros da unidade.", "pt"),
        ("Vacíe el depósito de polvo después de cada uso y lávelo con agua fría.", "es"),
        ("Empty the dust bin after every use and wash it with cold water once a month.", "en"),
        ("Esvazie o depósito de pó após cada uso e lave-o com água fria uma vez por mês.", "pt"),
        ("¿Qué dice el manual sobre las baterías?", "es"),
        ("A bateria leva quatro horas e não pode ser usada durante a carga.", "pt"),
    ],
)
def test_each_language_is_recognised(text: str, expected: str) -> None:
    assert detect_language(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "zzcanario qqfiltro xxtambor", "500 mg 8 h 12/34"])
def test_a_text_with_no_stop_word_has_no_language(text: str) -> None:
    assert detect_language(text) is None


def test_a_tie_between_two_languages_has_no_language() -> None:
    assert detect_language("the el") is None


def test_the_words_the_languages_share_do_not_decide() -> None:
    assert detect_language("de que") is None


def test_the_detector_is_deterministic() -> None:
    text = "Empty the dust bin when it is full."
    assert {detect_language(text) for _ in range(5)} == {"en"}


@pytest.mark.parametrize(
    "text",
    [
        "Nota: control dos semanas",
        "Nota: he comprado pan",
        "Has olvidado mi cumpleaños",
        "Nota: se da de alta",
    ],
)
def test_a_short_spanish_line_is_not_taken_for_another_language(text: str) -> None:
    """«he», «has», «da» and «dos» are common Spanish words: they are in no other list."""
    assert detect_language(text) not in {"en", "pt"}
