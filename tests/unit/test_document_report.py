"""The ingestion report and the dropped section (Plan 0092 Task 11, ADR 0043 decision 3, D-13).

The report holds counts and seconds, never a text; a section the secret detector flags is dropped
and every other one is kept. Canary text only, built directly: no file and no OCR. The IBAN is a
documentation sample, not an account.
"""

from __future__ import annotations

from dataclasses import replace
import time

import pytest
from server.memory.document_clean import clean_document
from server.memory.document_extract import (
    DOUBTFUL_OCR_BELOW,
    DocumentRefusedError,
    ExtractedText,
)
from server.memory.document_gate import EMPTY, NO_TEXT, NO_TEXT_IN_IMAGE
from server.memory.document_report import (
    HOLDS_A_CODE,
    NEAR_DUPLICATE_AT,
    IngestionReport,
    NearDuplicate,
    closest_source,
    near_duplicate_line,
    prepare_document,
    report_lines,
    shingles,
)

pytestmark = pytest.mark.unit

_IBAN = "DE89 3704 0044 0532 0130 00"
_DOUBTFUL = 0.30
_SURE = 1.0


_BASE = IngestionReport(
    has_pages=True,
    pages_text_layer=0,
    pages_ocr=0,
    pages_empty=0,
    pages_doubtful=0,
    repeated_lines=0,
    sections_dropped=0,
    seconds=1.0,
)


def test_the_pages_are_counted_by_how_they_were_read() -> None:
    text = ExtractedText(
        format="pdf",
        pages=("zztexto uno", "", "zzescaneo dudoso", "zzescaneo claro", "zztexto dos"),
        confidences=(None, None, _DOUBTFUL, _SURE, None),
    )

    _sections, report = prepare_document(text, started_at=time.monotonic())

    assert (report.pages_text_layer, report.pages_ocr, report.pages_empty) == (2, 2, 1)
    assert report.pages_doubtful == 1


def test_a_score_exactly_at_the_threshold_is_not_doubtful() -> None:
    text = ExtractedText(
        format="pdf", pages=("zzuno", "zzdos"), confidences=(DOUBTFUL_OCR_BELOW, _DOUBTFUL)
    )

    _sections, report = prepare_document(text, started_at=time.monotonic())

    assert report.pages_ocr == 2
    assert report.pages_doubtful == 1


def test_the_repeated_lines_removed_are_the_cleaners_count() -> None:
    pages = tuple(
        f"Clínica Canario · Manual\nzzcapitulo {word} del filtro.\nPágina {n} de 4"
        for n, word in enumerate(("alfa", "beta", "gamma", "delta"), start=1)
    )
    text = ExtractedText(format="pdf", pages=pages)

    _sections, report = prepare_document(text, started_at=time.monotonic())

    # The exact header keeps its first page (3 later ones go), the four page footers all go.
    assert clean_document(text).dropped_lines == 3 + 4
    assert report.repeated_lines == 3 + 4


def test_a_page_the_cleaning_leaves_empty_is_counted_as_empty() -> None:
    page = "Receta médica\nPaciente: Canario Uno\nAmoxicilina 500 mg c/8 h por 7 días."
    text = ExtractedText(format="pdf", pages=(page, page, page))

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert {s.page_from for s in sections} == {1}
    assert (report.pages_text_layer, report.pages_ocr, report.pages_empty) == (1, 0, 2)
    assert "Páginas: 1 con texto, 0 leídas por OCR, 2 vacías, 0 dudosas." in report_lines(report)


@pytest.mark.parametrize(
    "fmt, reason", [("pdf", NO_TEXT), ("image", NO_TEXT_IN_IMAGE), ("txt", EMPTY)]
)
def test_a_document_with_no_section_left_is_refused_as_a_document_with_no_text(
    fmt: str, reason: str
) -> None:
    text = ExtractedText(format=fmt, pages=("  \n", ""))  # type: ignore[arg-type]  # parametrized

    with pytest.raises(DocumentRefusedError) as raised:
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == reason


def test_a_flagged_section_is_dropped_and_the_others_kept_in_order() -> None:
    pages = (
        "zzprimera hoja del manual canario.",
        f"Para pagar usa la cuenta {_IBAN} del canario.",
        "zztercera hoja del manual canario.",
    )
    text = ExtractedText(format="pdf", pages=pages)

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert report.sections_dropped == 1
    assert [s.page_from for s in sections] == [1, 3]
    assert [s.position for s in sections] == [0, 1]
    assert all("DE89" not in s.body for s in sections)


_SPLIT = "La clave del wifi es\n\nZorro4821 y nada más.\n\nzzreceta tibia.\n\nzzhorno a doscientos grados."
_THREE_WAY = (
    "zzreceta tibia.\n\nla clave\n\ndel\n\nwifi es Zorro4821\n\nzzhorno a doscientos grados."
)


def test_a_secret_split_across_two_sections_drops_both() -> None:
    text = ExtractedText(format="txt", pages=(_SPLIT,))

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzreceta tibia.", "zzhorno a doscientos grados."]
    assert [s.position for s in sections] == [0, 1]
    assert report.sections_dropped == 2
    assert "Quité 2 secciones porque tenían una clave o un código." in report_lines(report)


def test_a_secret_only_the_whole_text_shows_refuses_the_document() -> None:
    """Three sections of a few words: no section and no boundary window holds the whole shape."""
    text = ExtractedText(format="txt", pages=(_THREE_WAY,))

    with pytest.raises(DocumentRefusedError) as raised:
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == HOLDS_A_CODE


def test_a_document_with_nothing_left_after_the_drop_is_refused() -> None:
    text = ExtractedText(format="txt", pages=("La clave del wifi: zorro4821.",))

    with pytest.raises(DocumentRefusedError) as raised:
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == HOLDS_A_CODE


_CODE_HEADING = "# Clave del wifi: Zorro4821"


def test_a_code_in_a_markdown_heading_drops_its_section() -> None:
    text = ExtractedText(
        format="md",
        pages=(f"{_CODE_HEADING}\n\nzzreceta tibia del canario.\n\n# Horno\n\nzzhorno tibio.\n",),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 1
    assert all("Zorro4821" not in s.heading for s in sections)


def test_a_section_under_a_heading_that_holds_a_code_is_dropped_too() -> None:
    """A deeper heading carries its parents in its path, so the code travels with it."""
    text = ExtractedText(
        format="md",
        pages=(f"{_CODE_HEADING}\n\n## Horno\n\nzzhorno tibio.\n\n# Otro\n\nzzotro.",),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzotro."]
    assert report.sections_dropped == 1


def test_a_code_in_a_word_heading_drops_its_section() -> None:
    text = ExtractedText(
        format="docx",
        pages=("## Clave del wifi: Zorro4821\n\nzzparrafo uno.\n\n# Horno\n\nzzhorno tibio.",),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 1


def test_a_heading_and_its_body_that_hold_the_code_together_are_dropped() -> None:
    text = ExtractedText(
        format="md",
        pages=("# La clave del wifi es\n\nZorro4821 y nada.\n\n# Horno\n\nzzhorno tibio.",),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 1


def test_a_heading_shared_by_several_sections_drops_all_of_them() -> None:
    long_paragraph = "zzpalabra " * 70  # two of them cannot share one 1,200-character section
    text = ExtractedText(
        format="md",
        pages=(
            f"{_CODE_HEADING}\n\n{long_paragraph}\n\n{long_paragraph}\n\n# Horno\n\nzzhorno tibio.",
        ),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


@pytest.mark.parametrize("padding", range(1170, 1198))
def test_an_iban_cut_between_two_sections_of_a_run_on_sentence_is_never_kept(
    padding: int,
) -> None:
    """The cutter splits a sentence over 1,200 characters at a space, which can fall in the IBAN."""
    run_on = ("zzpalabra " * 200)[:padding].rstrip() + f" {_IBAN} " + "zzcola " * 19 + "zzcola."
    text = ExtractedText(format="txt", pages=(f"{run_on}\n\nzzhorno tibio.",))

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert report.sections_dropped >= 1
    assert "zzhorno tibio." in [s.body for s in sections]
    kept = " ".join(s.body for s in sections)
    assert not any(part in kept for part in ("DE89", "3704", "0044", "0532", "0130"))


def test_a_second_secret_word_in_the_last_sentence_drops_the_value_that_starts_the_next_section() -> (
    None
):
    """«Pin: 1234.» flags the section alone and ends a sentence; its closing sentence still names a
    secret whose value is the next section's first word."""
    text = ExtractedText(
        format="txt",
        pages=(
            "Pin: 1234. La clave del wifi es la siguiente."
            "\n\nZorro4821 y no la compartas.\n\nzzhorno tibio.",
        ),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


def test_the_same_holds_across_a_pdf_page_boundary() -> None:
    text = ExtractedText(
        format="pdf",
        pages=(
            "zzintro. Pin: 1234. La clave del wifi es la siguiente.",
            "Zorro4821 y no la compartas. zzresto de la hoja.",
            "zzhoja limpia del manual canario.",
        ),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhoja limpia del manual canario."]
    assert report.sections_dropped == 2


def test_a_label_that_ends_the_previous_section_goes_with_the_flagged_one_that_follows() -> None:
    """The mirror: the section after holds a code alone, and its first sentence is the value."""
    text = ExtractedText(
        format="txt",
        pages=(
            "zzintro. La clave del wifi es la siguiente."
            "\n\nZorro4821. Pin: 5678 y nada más.\n\nzzhorno tibio.",
        ),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


_TWO_CODES = "La clave del wifi es Gato1234 y la clave del router es la siguiente."


def test_an_edge_sentence_with_its_own_code_and_a_second_secret_word_drops_the_next_value() -> None:
    text = ExtractedText(
        format="txt", pages=(f"{_TWO_CODES}\n\nZorro4821 y nada.\n\nzzhorno tibio.",)
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


def test_the_same_edge_across_a_pdf_page_boundary_drops_the_next_value() -> None:
    text = ExtractedText(
        format="pdf",
        pages=(_TWO_CODES, "Zorro4821 y nada.", "zzhoja limpia del manual canario."),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhoja limpia del manual canario."]
    assert report.sections_dropped == 2


@pytest.mark.parametrize(
    "flagged, neighbour",
    [
        (_TWO_CODES, "zzhorno tibio a doscientos grados."),
        ("Cuenta DE89 3704 0044 0532 0130 00 del canario.", "Dosis 1200 mg cada ocho horas."),
        ("Pin: 1234.", "Paso 2: gire 4500 veces."),
    ],
)
def test_a_neighbour_that_carries_no_part_of_the_code_is_kept(flagged: str, neighbour: str) -> None:
    text = ExtractedText(format="txt", pages=(f"{flagged}\n\n{neighbour}",))

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == [neighbour]
    assert report.sections_dropped == 1


def test_a_value_under_a_deeper_heading_is_dropped_though_the_heading_path_lengthens_the_window() -> (
    None
):
    """The parent title in the neighbour's view pushes the value past the detector's eight words."""
    text = ExtractedText(
        format="md",
        pages=(
            "# Notas\n\nPin: 1234. La clave del wifi es la siguiente.\n\n"
            "## Router\n\nZorro4821 y nada.\n\n## Horno\n\nzzhorno tibio.",
        ),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


def test_a_raw_page_none_of_whose_sections_was_dropped_still_refuses_a_pdf() -> None:
    """Five pages carry a running «Clave de acceso:» label the cleaner removes, a sixth holds an
    IBAN: dropping the sixth must not switch off the check of the other five."""
    values = ("Zorro4821", "Lince7733", "Puma1290", "Oso5521", "Gato3388")
    pages = tuple(
        f"Clave de acceso:\n{value}\nzzhoja {letter} del canario.\nzzfin {letter}."
        for value, letter in zip(values, "abcde", strict=True)
    )
    text = ExtractedText(
        format="pdf", pages=(*pages, f"Cuenta {_IBAN} zzhoja f del canario.\nzzfin f.")
    )

    with pytest.raises(DocumentRefusedError) as raised:
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == HOLDS_A_CODE


def test_a_flagged_section_cut_without_punctuation_drops_its_neighbour() -> None:
    text = ExtractedText(
        format="txt",
        pages=("Pin: 1234 y más texto sin punto\n\nzzvecino tibio.\n\nzzhorno tibio.",),
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzhorno tibio."]
    assert report.sections_dropped == 2


def test_a_flagged_section_that_closes_a_clean_sentence_keeps_its_neighbour() -> None:
    text = ExtractedText(
        format="txt", pages=("Pin: 1234. zzfin tibio.\n\nzzvecino tibio.\n\nzzhorno tibio.",)
    )

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert [s.body for s in sections] == ["zzvecino tibio.", "zzhorno tibio."]
    assert report.sections_dropped == 1


def test_a_label_the_cleaner_removed_still_refuses_the_document_when_nothing_was_dropped() -> None:
    values = ("Zorro4821", "Lince7733", "Puma1290", "Oso5521", "Gato3388")
    letters = "abcde"
    pages = tuple(
        f"Clave de acceso:\n{value}\nzzhoja {letter} del canario.\nzzfin {letter}."
        for value, letter in zip(values, letters, strict=True)
    )
    text = ExtractedText(format="pdf", pages=pages)

    with pytest.raises(DocumentRefusedError) as raised:
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == HOLDS_A_CODE


def test_a_document_without_a_code_drops_nothing() -> None:
    text = ExtractedText(format="txt", pages=("zzreceta canaria.\n\nzzhorno tibio.",))

    sections, report = prepare_document(text, started_at=time.monotonic())

    assert len(sections) >= 1
    assert report.sections_dropped == 0


def test_the_time_runs_from_the_start_it_was_given() -> None:
    text = ExtractedText(format="txt", pages=("zzreceta canaria.",))

    _sections, report = prepare_document(text, started_at=time.monotonic() - 12.0)

    assert 12.0 <= report.seconds < 60.0


def test_only_a_paged_format_counts_pages() -> None:
    word = ExtractedText(format="docx", pages=("zzparrafo uno.", "zzparrafo dos."))
    scan = ExtractedText(format="pdf", pages=("zzhoja",), confidences=(_SURE,))
    photo = ExtractedText(format="image", pages=("zzfoto",), confidences=(_SURE,))

    assert prepare_document(word, started_at=time.monotonic())[1].has_pages is False
    assert prepare_document(scan, started_at=time.monotonic())[1].has_pages is True
    assert prepare_document(photo, started_at=time.monotonic())[1].has_pages is True


def test_the_report_lines_are_closed_phrases_in_tuteo() -> None:
    lines = report_lines(
        replace(
            _BASE,
            pages_text_layer=100,
            pages_ocr=48,
            pages_empty=2,
            pages_doubtful=5,
            repeated_lines=300,
            sections_dropped=1,
            seconds=61.4,
        )
    )

    assert lines == [
        "Páginas: 100 con texto, 48 leídas por OCR, 2 vacías, 5 dudosas.",
        "Líneas repetidas quitadas: 300.",
        "Quité 1 sección porque tenía una clave o un código.",
        "Lectura: 61 s.",
    ]


def test_several_dropped_sections_use_the_plural_and_none_says_so() -> None:
    plural = report_lines(replace(_BASE, sections_dropped=3))
    none = report_lines(replace(_BASE, sections_dropped=0))

    assert "Quité 3 secciones porque tenían una clave o un código." in plural
    assert "No quité ninguna sección." in none


def test_the_pages_line_agrees_in_number() -> None:
    one = report_lines(replace(_BASE, pages_ocr=1, pages_empty=1, pages_doubtful=1))
    none = report_lines(replace(_BASE))
    many = report_lines(replace(_BASE, pages_ocr=2, pages_empty=3, pages_doubtful=4))

    assert "Páginas: 0 con texto, 1 leída por OCR, 1 vacía, 1 dudosa." in one
    assert "Páginas: 0 con texto, 0 leídas por OCR, 0 vacías, 0 dudosas." in none
    assert "Páginas: 0 con texto, 2 leídas por OCR, 3 vacías, 4 dudosas." in many


def test_a_format_without_pages_has_no_pages_line() -> None:
    lines = report_lines(replace(_BASE, has_pages=False))

    assert not any(line.startswith("Páginas") for line in lines)


def test_the_report_never_carries_a_text() -> None:
    pages = (
        f"zzsecretoa hoja con la cuenta {_IBAN}.",
        f"zzsecretob hoja con la cuenta {_IBAN}.",
        "zzlimpia hoja del manual canario.",
    )
    text = ExtractedText(format="pdf", pages=pages)

    _sections, report = prepare_document(text, started_at=time.monotonic())
    shown = "\n".join(report_lines(report)) + repr(report)

    assert "zzsecreto" not in shown
    assert "DE89" not in shown


# --- the near-duplicate line (Plan 0093 Task 7, D-33) --------------------------------------------

_VOCABULARY = [
    "alfa",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "eta",
    "theta",
    "iota",
    "kappa",
    "lambda",
    "sigma",
    "omicron",
    "tau",
    "upsilon",
    "phi",
    "chi",
    "psi",
    "omega",
    "nu",
    "xi",
    "rho",
    "pi",
    "mu",
    "canario",
    "hilo",
    "cobre",
    "sauce",
    "roble",
    "pino",
    "nube",
    "lago",
    "cima",
    "valle",
    "isla",
    "duna",
    "bahia",
    "cabo",
    "faro",
    "muelle",
    "puente",
    "torre",
    "arco",
    "domo",
    "patio",
    "jardin",
    "huerto",
    "prado",
    "monte",
]


def _canary_text(seed: int, sentences: int) -> str:
    """Invented prose: ``sentences`` sentences of six words, fixed by ``seed``."""
    words = _VOCABULARY
    return " ".join(
        "El "
        + " ".join(words[(seed * 31 + n * 17 + k * 5) % len(words)] for k in range(6))
        + f" informe{n}."
        for n in range(sentences)
    )


def test_an_identical_text_is_a_full_match_and_names_only_the_source() -> None:
    text = _canary_text(1, 40)
    stored = {7: shingles((text,))}

    found = closest_source(shingles((text,)), stored)

    assert found == NearDuplicate(source_id=7, percent=100)
    assert near_duplicate_line(found) == "Texto casi igual al de [7]: 100 % coincide."


def test_a_text_edited_in_a_few_places_is_a_near_duplicate() -> None:
    text = _canary_text(1, 40)
    edited = text.replace("informe5.", "informe5 corregido.").replace("informe20.", "nueva linea.")

    found = closest_source(shingles((edited,)), {3: shingles((text,))})

    assert found is not None
    assert found.source_id == 3
    assert found.percent >= round(NEAR_DUPLICATE_AT * 100)


def test_two_documents_of_one_template_with_other_findings_are_not_near_duplicates() -> None:
    template = _canary_text(1, 20)
    one = template + " " + _canary_text(2, 20)
    other = template + " " + _canary_text(3, 20)

    assert closest_source(shingles((one,)), {1: shingles((other,))}) is None


def test_unrelated_texts_and_texts_too_short_to_compare_are_not_near_duplicates() -> None:
    assert (
        closest_source(shingles((_canary_text(1, 30),)), {1: shingles((_canary_text(9, 30),))})
        is None
    )
    short = shingles(("tres palabras sueltas",))
    assert short == frozenset()
    assert closest_source(short, {1: short}) is None


def test_the_closest_of_several_stored_sources_is_named() -> None:
    text = _canary_text(1, 40)
    stored = {
        1: shingles((_canary_text(5, 40),)),
        2: shingles((text.replace("informe3.", "otra."),)),
        3: shingles((_canary_text(6, 40),)),
    }

    found = closest_source(shingles((text,)), stored)

    assert found is not None
    assert found.source_id == 2


def test_case_punctuation_and_page_breaks_do_not_hide_a_near_duplicate() -> None:
    text = _canary_text(1, 40)
    pages = (text[: len(text) // 2].upper(), text[len(text) // 2 :].replace(".", " ;"))

    found = closest_source(shingles(pages), {4: shingles((text,))})

    assert found is not None
    assert found.percent >= 90


def test_the_line_for_no_match_says_so_and_a_match_never_shows_a_text() -> None:
    assert near_duplicate_line(None) == "No se parece a ningún documento guardado."
    assert "informe" not in near_duplicate_line(NearDuplicate(source_id=4, percent=93))


def test_the_report_lines_can_leave_out_the_time_of_the_cut() -> None:
    assert any(line.startswith("Lectura: ") for line in report_lines(_BASE))
    assert not any(line.startswith("Lectura: ") for line in report_lines(_BASE, with_time=False))


# --- a recording's sections are short (Plan 0094 Task 5 review) ---------------------------------

_LABELLED = "La clave del wifi es Zorro4821."
_BARE = "Zorro4821."


def _harmless(first: int, count: int) -> str:
    return " ".join(
        f"El canario canta la nota {n} en el patio." for n in range(first, first + count)
    )


@pytest.mark.parametrize("stored", ["audio", "video"])
def test_a_code_repeated_without_its_label_in_a_recording_is_never_kept(stored: str) -> None:
    """A section of up to 1,200 characters held both; the short ones do not."""
    note = f"{_LABELLED} {_harmless(0, 5)} {_BARE}"
    text = ExtractedText(format=stored, pages=(note,))  # type: ignore[arg-type]  # parametrized

    with pytest.raises(DocumentRefusedError) as raised:  # every section is near the code
        prepare_document(text, started_at=time.monotonic())

    assert raised.value.reason == HOLDS_A_CODE


@pytest.mark.parametrize("first, second", [(_LABELLED, _BARE), (_BARE, _LABELLED)])
def test_a_recording_keeps_what_is_far_from_its_code(first: str, second: str) -> None:
    opening = "La jaula canaria abre la nota."
    closing = "El horno canario queda tibio al final."
    note = " ".join(
        [opening, _harmless(0, 40), first, _harmless(40, 5), second, _harmless(45, 40), closing]
    )

    sections, report = prepare_document(
        ExtractedText(format="audio", pages=(note,)), started_at=time.monotonic()
    )

    kept = " ".join(s.body for s in sections)
    assert opening in kept
    assert closing in kept
    assert "Zorro4821" not in kept
    assert report.sections_dropped > 1
