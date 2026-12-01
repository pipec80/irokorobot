"""Cleaning a PDF's page text: running headers and footers, hyphenated words (Plan 0092 Task 8).

ADR 0043 decision 2. Canary text only; the texts are built directly, with no file and no OCR.
"""

from __future__ import annotations

import pytest
from server.memory.document_clean import clean_document
from server.memory.document_extract import ExtractedText
from server.memory.document_sections import cut_sections

pytestmark = pytest.mark.unit

_HEADER = "Manual Canario · Lavadora WM12"
_PAGES = 4


def _page(number: int, *body: str) -> str:
    """One canary page: the running header, the body lines, the «Página N de M» footer."""
    return "\n".join([_HEADER, *body, f"Página {number} de {_PAGES}"])


_OPENINGS = ("alfa", "beta", "gamma", "delta")


def _manual() -> ExtractedText:
    """A four-page PDF whose body lines are unique to their page (digits sit mid-page)."""
    pages = tuple(
        _page(
            n,
            f"zzcapitulo {word} del filtro canario.",
            f"Dosis: {n}00 mg cada ocho horas.",
            f"Código de producto {n}2345.",
            f"zzfin {word} de la hoja.",
        )
        for n, word in enumerate(_OPENINGS, start=1)
    )
    return ExtractedText(format="pdf", pages=pages, confidences=(0.9, None, 0.8, 0.7))


def test_the_running_header_and_footer_reach_no_stored_section() -> None:
    sections = cut_sections(_manual(), max_chars=1200)

    assert len(sections) == _PAGES
    for section in sections:
        assert "Manual Canario" not in section.body
        assert "Página" not in section.body
    assert [s.page_from for s in sections] == [1, 2, 3, 4]
    assert [s.ocr_confidence for s in sections] == [0.9, None, 0.8, 0.7]


def test_a_footer_that_repeats_only_after_masking_its_digits_is_dropped() -> None:
    cleaned = clean_document(_manual())

    assert all("Página" not in page for page in cleaned.pages)
    assert all(_HEADER not in page for page in cleaned.pages)
    assert cleaned.dropped_lines == 2 * _PAGES


def test_a_body_line_with_its_own_number_unit_or_code_is_kept() -> None:
    cleaned = clean_document(_manual())

    for n, page in enumerate(cleaned.pages, start=1):
        assert f"Dosis: {n}00 mg cada ocho horas." in page
        assert f"Código de producto {n}2345." in page


def test_a_masked_repeat_in_the_page_edge_zone_only() -> None:
    """A number-bearing line that is not among a page's first or last two lines stays."""
    words = (("alfa", "beta"), ("gamma", "delta"), ("epsilon", "zeta"))
    pages = tuple(
        f"{a}\n{b}\nmedio uno {a}\nPedido nº {n}\nmedio dos {b}\ncierre {a}\nfin {b}"
        for n, (a, b) in enumerate(words, start=1)
    )

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert all(f"Pedido nº {n}" in page for n, page in enumerate(cleaned.pages, start=1))
    assert cleaned.dropped_lines == 0


def test_a_hyphenated_word_is_joined_inside_a_page() -> None:
    pages = ("El medica-\nmento cansa.\nOtra línea.", "Segunda hoja.")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages[0] == "El medicamento cansa.\nOtra línea."


def test_accented_lowercase_letters_join_too() -> None:
    cleaned = clean_document(ExtractedText(format="pdf", pages=("la informa-\nción útil", "x")))

    assert cleaned.pages[0] == "la información útil"


def test_a_hyphen_before_a_digit_or_capital_is_never_joined() -> None:
    page = "Modelo WM-\n12 y Canario-\nUno y a-\n7"

    cleaned = clean_document(ExtractedText(format="pdf", pages=(page, "otra")))

    assert cleaned.pages[0] == page


def test_a_word_is_never_joined_across_two_pages() -> None:
    pages = ("termina en medica-", "mento empieza la otra")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == pages


def test_a_single_page_document_is_unchanged() -> None:
    text = ExtractedText(format="pdf", pages=("Cabecera\nel medica-\nmento\nPágina 1 de 1",))

    cleaned = clean_document(text)

    assert cleaned.pages == text.pages
    assert cleaned.dropped_lines == 0


@pytest.mark.parametrize("fmt", ["txt", "md", "docx", "xlsx", "csv", "image", "audio", "video"])
def test_every_other_format_is_unchanged(fmt: str) -> None:
    pages = tuple(f"{_HEADER}\nel medica-\nmento\nPágina {n} de 3" for n in (1, 2, 3))
    text = ExtractedText(format=fmt, pages=pages)  # type: ignore[arg-type]  # parametrized literal

    cleaned = clean_document(text)

    assert cleaned.pages == pages
    assert cleaned.dropped_lines == 0


def test_page_count_order_and_confidences_survive() -> None:
    text = _manual()

    cleaned = clean_document(text)
    zipped = ExtractedText(format="pdf", pages=cleaned.pages, confidences=text.confidences)

    assert len(cleaned.pages) == len(text.pages)
    assert zipped.confidences == (0.9, None, 0.8, 0.7)
    assert [p.splitlines()[0] for p in cleaned.pages] == [
        f"zzcapitulo {word} del filtro canario." for word in _OPENINGS
    ]


def test_a_real_line_shared_by_both_pages_of_a_two_page_pdf_is_kept() -> None:
    pages = ("Hola\nDosis: 500 mg\nzzuno", "Dosis: 500 mg\nzzdos\nAdios")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == pages
    assert cleaned.dropped_lines == 0


def test_a_line_on_two_of_three_pages_is_kept() -> None:
    pages = ("alfa\nDosis: 500 mg\nzzuno", "beta\nDosis: 500 mg\nzzdos", "gamma\nzztres\nfin")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == pages
    assert cleaned.dropped_lines == 0


def test_a_header_on_all_three_of_three_pages_is_dropped() -> None:
    pages = tuple(f"{_HEADER}\nzzcuerpo {word}" for word in ("alfa", "beta", "gamma"))

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == ("zzcuerpo alfa", "zzcuerpo beta", "zzcuerpo gamma")
    assert cleaned.dropped_lines == 3


def test_a_header_and_footer_with_trailing_spaces_are_still_dropped() -> None:
    pages = tuple(
        f"{_HEADER}  \nzzcuerpo {word}\nPágina {n} de 3 "
        for n, word in enumerate(("alfa", "beta", "gamma"), start=1)
    )

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == ("zzcuerpo alfa", "zzcuerpo beta", "zzcuerpo gamma")
    assert cleaned.dropped_lines == 6


def test_a_page_made_only_of_repeated_lines_stays_a_page() -> None:
    pages = (_HEADER, _HEADER, _HEADER, "texto propio")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == ("", "", "", "texto propio")
