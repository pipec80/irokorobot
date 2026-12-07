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


def test_the_page_footer_reaches_no_section_and_the_exact_header_only_the_first() -> None:
    sections = cut_sections(_manual(), max_chars=1200)

    assert len(sections) == _PAGES
    for section in sections:
        assert "Página" not in section.body
    # F4a: an exact repeat keeps its first occurrence and loses the later ones.
    assert [("Manual Canario" in s.body) for s in sections] == [True, False, False, False]
    assert [s.page_from for s in sections] == [1, 2, 3, 4]
    assert [s.ocr_confidence for s in sections] == [0.9, None, 0.8, 0.7]


def test_a_footer_that_repeats_only_after_masking_its_digits_is_dropped() -> None:
    cleaned = clean_document(_manual())

    assert all("Página" not in page for page in cleaned.pages)
    assert [_HEADER in page for page in cleaned.pages] == [True, False, False, False]
    assert cleaned.dropped_lines == (_PAGES - 1) + _PAGES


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
    # Four body lines on every page, the first page also keeping the header above them.
    assert [p.splitlines()[-4] for p in cleaned.pages] == [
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


def test_a_header_on_all_three_of_three_pages_keeps_its_first_occurrence() -> None:
    pages = tuple(f"{_HEADER}\nzzcuerpo {word}" for word in ("alfa", "beta", "gamma"))

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == (f"{_HEADER}\nzzcuerpo alfa", "zzcuerpo beta", "zzcuerpo gamma")
    assert cleaned.dropped_lines == 2


def test_a_header_and_footer_with_trailing_spaces_are_still_dropped() -> None:
    pages = tuple(
        f"{_HEADER}  \nzzcuerpo {word}\nPágina {n} de 3 "
        for n, word in enumerate(("alfa", "beta", "gamma"), start=1)
    )

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == (f"{_HEADER}  \nzzcuerpo alfa", "zzcuerpo beta", "zzcuerpo gamma")
    assert cleaned.dropped_lines == 2 + 3


def test_a_page_made_only_of_repeated_lines_stays_a_page() -> None:
    pages = (_HEADER, _HEADER, _HEADER, "texto propio")

    cleaned = clean_document(ExtractedText(format="pdf", pages=pages))

    assert cleaned.pages == (_HEADER, "", "", "texto propio")


# --- Final review F3/F4: a figure of its own is never a page counter ----------------------------


def _pdf(*pages: str) -> ExtractedText:
    return ExtractedText(format="pdf", pages=pages)


def test_a_running_header_with_a_page_label_is_dropped_on_every_page() -> None:
    pages = tuple(
        f"Clínica Canario — Confidencial — Pág. {n} de {_PAGES}\nzzcuerpo {word} del informe."
        for n, word in enumerate(_OPENINGS, start=1)
    )

    cleaned = clean_document(_pdf(*pages))

    assert cleaned.pages == tuple(f"zzcuerpo {word} del informe." for word in _OPENINGS)
    assert cleaned.dropped_lines == _PAGES


def test_a_footer_whose_number_is_the_page_plus_a_constant_is_dropped() -> None:
    pages = tuple(f"zzcuerpo {word}\nFolio interno {n + 10}" for n, word in enumerate(_OPENINGS, 1))

    cleaned = clean_document(_pdf(*pages))

    assert cleaned.pages == tuple(f"zzcuerpo {word}" for word in _OPENINGS)


@pytest.mark.parametrize("label", ["Pág. {n}", "Pag {n} de 9", "PÁGINA {n}", "pagina {n}"])
def test_a_page_label_that_skips_numbers_is_still_a_page_label(label: str) -> None:
    # The numbers skip (no constant offset from the page), so only the label itself tells.
    pages = tuple(
        f"zzcuerpo {word}\n{label.format(n=n)}"
        for word, n in zip(_OPENINGS, (1, 2, 4, 7), strict=True)
    )

    cleaned = clean_document(_pdf(*pages))

    assert cleaned.pages == tuple(f"zzcuerpo {word}" for word in _OPENINGS)


def test_the_dose_on_the_last_line_of_each_page_is_kept() -> None:
    doses = (250, 500, 750, 1000, 125, 50)
    pages = tuple(
        "\n".join(
            [
                f"Informe diario {n}",
                *(f"Linea propia {k} del dia {n} sin cifras" for k in range(8)),
                f"Dosis indicada: {dose} mg",
            ]
        )
        for n, dose in enumerate(doses, start=1)
    )

    cleaned = clean_document(_pdf(*pages))

    for dose, page in zip(doses, cleaned.pages, strict=True):
        assert page.splitlines()[-1] == f"Dosis indicada: {dose} mg"


def test_a_total_with_thousands_on_the_last_line_of_each_page_is_kept() -> None:
    totals = ("12.345", "9.870", "15.002", "11.111")
    pages = tuple(
        f"Boleta de luz\nConsumo del mes en kWh {word}.\nTotal a pagar: ${total}"
        for word, total in zip(_OPENINGS, totals, strict=True)
    )

    cleaned = clean_document(_pdf(*pages))

    for total, page in zip(totals, cleaned.pages, strict=True):
        assert page.splitlines()[-1] == f"Total a pagar: ${total}"


def test_an_exact_warning_on_every_page_stays_on_the_first_only() -> None:
    warning = "No mezclar con alcohol."
    pages = tuple(
        f"Capítulo {word}\nzzcuerpo {word}.\n{warning}\nPág. {n}"
        for n, word in enumerate(_OPENINGS, start=1)
    )

    cleaned = clean_document(_pdf(*pages))

    assert [warning in page for page in cleaned.pages] == [True, False, False, False]
    assert all("Pág." not in page for page in cleaned.pages)


@pytest.mark.parametrize(
    "footer",
    ["Página {n} de 120", "Rev. 2024 | {n}", "Manual WM12 · {n}", "{n}/120", "- {n} -"],
)
def test_a_counter_whose_other_numbers_never_change_is_still_dropped(footer: str) -> None:
    pages = tuple(
        f"zzcuerpo {word}.\n{footer.format(n=n)}" for n, word in enumerate(_OPENINGS, start=1)
    )

    cleaned = clean_document(_pdf(*pages))

    assert cleaned.pages == tuple(f"zzcuerpo {word}." for word in _OPENINGS)


def test_a_day_diary_with_a_dose_that_changes_per_day_is_kept() -> None:
    doses = (40, 30, 20, 10)
    pages = tuple(
        f"zzcuerpo {word}.\nDía {n}: tomar {dose} mg de prednisona"
        for n, (word, dose) in enumerate(zip(_OPENINGS, doses, strict=True), start=1)
    )

    cleaned = clean_document(_pdf(*pages))

    assert cleaned.pages == pages
    assert cleaned.dropped_lines == 0


def test_a_weekly_table_with_a_changing_figure_is_kept_whole() -> None:
    doses = (20, 15, 10, 5)
    pages = tuple(f"Pauta Canario\nSemana {n}: {dose} mg" for n, dose in enumerate(doses, start=1))

    cleaned = clean_document(_pdf(*pages))

    assert [page.splitlines()[-1] for page in cleaned.pages] == [
        f"Semana {n}: {dose} mg" for n, dose in enumerate(doses, start=1)
    ]


def test_three_identical_pages_keep_the_first_one_whole() -> None:
    page = "Receta médica\nPaciente: Canario Uno\nAmoxicilina 500 mg c/8 h por 7 días."

    cleaned = clean_document(_pdf(page, page, page))

    assert cleaned.pages == (page, "", "")
    assert cleaned.dropped_lines == 6
