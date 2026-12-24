"""Cutting a document into sections under the embedding window (Plan 0088 Task B2, D-10).

Canary text only.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
import random

import pytest
from server.memory import document_answer, document_office, document_sections
from server.memory.document_extract import DocumentRefusedError, ExtractedText
from server.memory.document_sections import (
    AUDIO_SECTION_MAX_CHARS,
    LEAD_MARKERS,
    SECTION_MAX_CHARS,
    cut_sections,
    holds_a_marker,
)

pytestmark = pytest.mark.unit

_SHARED = ("CELL_SEPARATOR", "PATH_JOIN", "_PATH_JOIN", "_SEPARATOR")

_MD = """# Manual canario

zzintro de la máquina.

## Filtro

zzfiltro uno.

zzfiltro dos.

### Limpieza

zzlimpieza.
"""


def test_a_word_file_keeps_its_headings_as_section_headings() -> None:
    """Final review C1: a new format must give sections, or it is stored empty."""
    page = "# Garantía qqlavaqq\n\nzzfiltro cada seis meses.\n\n## Piezas\n\nPieza: filtro"

    sections = cut_sections(ExtractedText(format="docx", pages=(page,)), max_chars=1200)

    assert [(s.heading, s.body) for s in sections] == [
        ("Garantía qqlavaqq", "zzfiltro cada seis meses."),
        ("Garantía qqlavaqq > Piezas", "Pieza: filtro"),
    ]


def test_each_sheet_of_an_excel_file_is_its_own_heading() -> None:
    pages = ("## Gastos\nAño: 2026; Monto: 9990", "## Ingresos\nMes: enero; Monto: 10")

    sections = cut_sections(ExtractedText(format="xlsx", pages=pages), max_chars=1200)

    assert [(s.heading, s.body) for s in sections] == [
        ("Gastos", "Año: 2026; Monto: 9990"),
        ("Ingresos", "Mes: enero; Monto: 10"),
    ]


@pytest.mark.parametrize("stored", ["csv", "xlsx", "docx"])
def test_a_table_row_stays_whole_and_on_its_own_line(stored: str) -> None:
    # Hardware, 2026-11-30: a sheet's rows were folded into one line and cut mid-row, so the
    # answer quoted the sheet's start instead of the asked row.
    rows = [f"Mes: gasto{n}; Enero: {n}; Febrero: {n * 2}" for n in range(60)]

    sections = cut_sections(
        ExtractedText(format=stored, pages=("\n".join(rows),)),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=1200,
    )

    assert len(sections) > 1
    kept = [line for s in sections for line in s.body.split("\n\n")]
    assert kept == rows


def test_a_sheet_title_heads_the_sections_of_each_of_its_tables() -> None:
    """Plan 0092 Task 9b: the title row of a sheet with two tables is their heading."""
    page = (
        "## Inventario\n### Inventario del taller Canario\n"
        "Herramienta: Taladro Canario; Cantidad: 3\n"
        "Repuesto: Motor 220; Cantidad: 4"
    )

    sections = cut_sections(ExtractedText(format="xlsx", pages=(page,)), max_chars=1200)

    assert [(s.heading, s.body) for s in sections] == [
        (
            "Inventario > Inventario del taller Canario",
            "Herramienta: Taladro Canario; Cantidad: 3\n\nRepuesto: Motor 220; Cantidad: 4",
        )
    ]


@pytest.mark.parametrize("stored", ["csv", "xlsx"])
def test_a_table_row_longer_than_the_cap_is_never_split(stored: str) -> None:
    """Plan 0092 Task 9b: a wide row (many columns) over the cap is one section on its own; the
    rows around it still pack under the cap."""
    wide = "; ".join(f"Columna{n}: valor{n}" for n in range(50))
    assert document_sections.TABLE_SECTION_MAX_CHARS < len(wide) <= SECTION_MAX_CHARS
    short = ["Mes: uno; Enero: 1", "Mes: dos; Enero: 2"]
    page = "\n".join([*short, wide, *short])

    sections = cut_sections(
        ExtractedText(format=stored, pages=(page,)),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=SECTION_MAX_CHARS,
    )

    assert [s.body for s in sections] == [
        "\n\n".join(short),
        wide,
        "\n\n".join(short),
    ]


@pytest.mark.parametrize("stored", ["csv", "xlsx"])
def test_a_table_row_over_the_row_ceiling_is_cut_at_its_cells_and_keeps_its_first(
    stored: str,
) -> None:
    """Review: a kept-whole row has a ceiling (the stored section cap); above it the row is cut at
    its «; » cell boundaries and each piece starts with the row's first cell."""
    ceiling = document_sections.TABLE_ROW_MAX_CHARS
    assert ceiling == SECTION_MAX_CHARS  # a stored body is at most 1,200 characters (migration 023)
    cells = [f"Columna{n}: valor{n}" for n in range(400)]
    row = "; ".join(cells)
    assert len(row) > 2 * ceiling

    sections = cut_sections(
        ExtractedText(format=stored, pages=(row,)),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=SECTION_MAX_CHARS,
    )

    assert len(sections) > 1
    assert all(len(s.body) <= ceiling for s in sections)
    assert all(s.body.startswith(cells[0]) for s in sections)
    kept = {cell for s in sections for cell in s.body.split("; ")}
    assert kept == set(cells)


@pytest.mark.parametrize("stored", ["csv", "xlsx"])
def test_no_table_section_passes_the_stored_cap_even_for_a_1500_character_row(
    stored: str,
) -> None:
    """Fix round 2: ``document_sections.body`` is CHECKed to 1,200 characters (migration 023); a
    row of 1,201 to 3,200 characters reached the store and failed the insert."""
    cells = [f"Columna{n}: valor{n}" for n in range(75)]
    row = "; ".join(cells)
    assert SECTION_MAX_CHARS < len(row) <= 1600
    page = "\n".join(["Mes: uno; Enero: 1", row, "Mes: dos; Enero: 2"])

    sections = cut_sections(
        ExtractedText(format=stored, pages=(page,)),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=SECTION_MAX_CHARS,
    )

    assert all(len(s.body) <= SECTION_MAX_CHARS for s in sections)
    long_pieces = [s.body for s in sections if s.body.startswith(cells[0])]
    assert len(long_pieces) == 2
    # The tail piece may share its section with the next row (kept apart by a blank line).
    pieces = [body.split("\n\n")[0] for body in long_pieces]
    assert {cell for piece in pieces for cell in piece.split("; ")} == set(cells)


@pytest.mark.parametrize("stored", ["csv", "xlsx"])
def test_a_sheet_s_section_stays_under_the_table_cap(stored: str) -> None:
    # Hardware, 2026-11-30: a 1,092-character numeric section passed the embedding model's
    # 512 tokens (about 2 characters per token on figures; 1,050 fit).
    rows = [f"Mes: g{n}; Enero: 20585; Febrero: 26128; Marzo: 19869" for n in range(40)]

    sections = cut_sections(
        ExtractedText(format=stored, pages=("\n".join(rows),)),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=SECTION_MAX_CHARS,
    )

    assert max(len(s.body) for s in sections) <= document_sections.TABLE_SECTION_MAX_CHARS == 800


@pytest.mark.parametrize("stored", ["csv", "image", "audio", "video"])
def test_a_csv_a_photo_and_a_recording_are_cut_by_page(stored: str) -> None:
    pages = ("zzuno qqlavaqq", "zzdos qqlavaqq")

    sections = cut_sections(ExtractedText(format=stored, pages=pages), max_chars=1200)  # type: ignore[arg-type]  # the parametrized literal

    assert [s.body for s in sections] == list(pages)


def _spoken_page(tag: str) -> str:
    """About 600 characters of punctuated canary sentences, as one window of a transcript."""
    return "\n".join(
        f"El canario {tag} canta la nota {n}  en la jaula del patio." for n in range(12)
    )


@pytest.mark.parametrize("stored", ["audio", "video"])
def test_an_audio_transcript_is_cut_into_short_sections(stored: str) -> None:
    """Plan 0094 F-17: a recording stored as one long section could never be read aloud."""
    pages = (_spoken_page("uno"), _spoken_page("dos"))

    sections = cut_sections(
        ExtractedText(format=stored, pages=pages),  # type: ignore[arg-type]  # the parametrized literal
        max_chars=SECTION_MAX_CHARS,
    )

    assert max(len(s.body) for s in sections) <= AUDIO_SECTION_MAX_CHARS
    assert all(s.body.endswith(".") for s in sections)  # whole sentences only
    assert " ".join(s.body for s in sections) == " ".join(" ".join(p.split()) for p in pages)


def test_an_audio_sentence_longer_than_the_cap_is_never_cut() -> None:
    """An exception never leaves what it excepts: the sentence stays whole."""
    sentence = f"{'zzpalabra ' * 29}zzfinal a."
    assert len(sentence) == 300

    (section,) = cut_sections(
        ExtractedText(format="audio", pages=(sentence,)), max_chars=SECTION_MAX_CHARS
    )

    assert section.body == sentence


def test_an_audio_sentence_over_the_section_cap_is_cut_only_at_that_cap() -> None:
    """A transcript with no punctuation is one sentence: cut at the section cap, not shorter."""
    words = " ".join(["zzpalabra"] * 300)

    sections = cut_sections(
        ExtractedText(format="audio", pages=(words,)), max_chars=SECTION_MAX_CHARS
    )

    lengths = [len(s.body) for s in sections]
    assert max(lengths) <= SECTION_MAX_CHARS
    assert all(length > AUDIO_SECTION_MAX_CHARS for length in lengths[:-1])
    assert " ".join(s.body for s in sections) == words


def test_a_pdf_keeps_the_section_cap() -> None:
    page = " ".join(["Una frase canaria de prueba."] * 34)
    assert 900 < len(page) <= SECTION_MAX_CHARS

    (section,) = cut_sections(
        ExtractedText(format="pdf", pages=(page,)), max_chars=SECTION_MAX_CHARS
    )

    assert section.body == page


def test_the_audio_cap_is_the_answer_lead_in_cap() -> None:
    """A sentence packed into a transcript's section can always be quoted as a lead-in."""
    assert AUDIO_SECTION_MAX_CHARS == document_answer._LEAD_IN_MAX_CHARS


def test_a_long_pdf_may_hold_up_to_4000_sections() -> None:
    """Pipec, 2026-11-30: a 750-page scan gives about 2,250 sections; it must not be thrown
    away after its OCR. Every other format keeps 2,000."""

    def word(n: int) -> str:
        """Base-26 letters of *n*: unique per page and with no digit for the cleaner to mask."""
        letters = ""
        while True:
            n, rest = divmod(n, 26)
            letters = chr(ord("a") + rest) + letters
            if n == 0:
                return letters

    pages = tuple(f"zzpagina {word(n)}" for n in range(4000))

    assert len(cut_sections(ExtractedText(format="pdf", pages=pages), max_chars=1200)) == 4000
    with pytest.raises(DocumentRefusedError):
        cut_sections(ExtractedText(format="pdf", pages=(*pages, "una más")), max_chars=1200)
    with pytest.raises(DocumentRefusedError):
        cut_sections(ExtractedText(format="csv", pages=pages[:2001]), max_chars=1200)
    assert document_sections.max_sections("pdf") == 4000
    assert document_sections.max_sections("docx") == 2000


def test_markdown_keeps_its_heading_path() -> None:
    sections = cut_sections(ExtractedText(format="md", pages=(_MD,)), max_chars=SECTION_MAX_CHARS)

    assert [(s.position, s.heading, s.body) for s in sections] == [
        (0, "Manual canario", "zzintro de la máquina."),
        (1, "Manual canario > Filtro", "zzfiltro uno.\n\nzzfiltro dos."),
        (2, "Manual canario > Filtro > Limpieza", "zzlimpieza."),
    ]


def test_text_is_cut_at_blank_lines() -> None:
    text = ExtractedText(format="txt", pages=("zzuno\nsigue\n\n\n zzdos \n",))

    sections = cut_sections(text, max_chars=SECTION_MAX_CHARS)

    assert [s.body for s in sections] == ["zzuno sigue", "zzdos"]
    assert all(s.heading == "" for s in sections)


def test_a_pdf_is_cut_by_page() -> None:
    text = ExtractedText(format="pdf", pages=("zzpagina\nuno", "", "zzpagina dos"))

    assert [s.body for s in cut_sections(text, max_chars=SECTION_MAX_CHARS)] == [
        "zzpagina uno",
        "zzpagina dos",
    ]


# --- pages and OCR confidence reach every section (Plan 0092 Task 7, ADR 0043 decision 2) ------


def test_extracted_text_holds_one_confidence_per_page_none_by_default() -> None:
    assert ExtractedText(format="pdf", pages=("zzuno", "zzdos")).confidences == (None, None)
    with_scores = ExtractedText(format="pdf", pages=("zzuno", "zzdos"), confidences=(None, 0.5))
    assert with_scores.confidences == (None, 0.5)
    with pytest.raises(ValueError, match="one confidence per page"):
        ExtractedText(format="pdf", pages=("zzuno", "zzdos"), confidences=(0.5,))


def test_every_pdf_section_names_its_page_and_never_spans_two() -> None:
    text = ExtractedText(
        format="pdf",
        pages=("zzpagina uno", "", "zzpagina tres\n\nzzotro párrafo"),
        confidences=(None, None, 0.62),
    )

    sections = cut_sections(text, max_chars=SECTION_MAX_CHARS)

    assert [(s.body, s.page_from, s.page_to, s.ocr_confidence) for s in sections] == [
        ("zzpagina uno", 1, 1, None),
        ("zzpagina tres\n\nzzotro párrafo", 3, 3, 0.62),
    ]


def test_a_long_pdf_page_cut_in_pieces_keeps_its_page_and_confidence_on_each() -> None:
    sentence = "zzfrase canaria que se repite."
    text = ExtractedText(
        format="pdf",
        pages=(" ".join([sentence] * 10), "zzsiguiente"),
        confidences=(0.7, 0.9),
    )

    sections = cut_sections(text, max_chars=100)

    assert len(sections) > 2
    assert {(s.page_from, s.page_to, s.ocr_confidence) for s in sections[:-1]} == {(1, 1, 0.7)}
    assert (sections[-1].page_from, sections[-1].page_to, sections[-1].ocr_confidence) == (
        2,
        2,
        0.9,
    )


def test_a_photo_has_a_confidence_but_no_page() -> None:
    text = ExtractedText(format="image", pages=("zzboleta qqlavaqq",), confidences=(0.81,))

    (section,) = cut_sections(text, max_chars=SECTION_MAX_CHARS)

    assert (section.page_from, section.page_to, section.ocr_confidence) == (None, None, 0.81)


@pytest.mark.parametrize("stored", ["md", "txt", "docx", "xlsx", "csv", "audio", "video"])
def test_the_other_formats_keep_no_page_and_no_confidence(stored: str) -> None:
    text = ExtractedText(format=stored, pages=("## zzuno\nzzcuerpo",))  # type: ignore[arg-type]  # the parametrized literal

    sections = cut_sections(text, max_chars=SECTION_MAX_CHARS)

    assert sections
    assert {(s.page_from, s.page_to, s.ocr_confidence) for s in sections} == {(None, None, None)}


def test_no_section_exceeds_the_cap_and_no_word_is_lost() -> None:
    sentence = "zzfrase canaria que se repite muchas veces."
    long_paragraph = " ".join([sentence] * 80)
    one_long_word = "z" * 130
    text = ExtractedText(format="txt", pages=(f"{long_paragraph}\n\n{one_long_word}",))

    sections = cut_sections(text, max_chars=100)

    assert all(1 <= len(s.body) <= 100 for s in sections)
    words = " ".join(s.body for s in sections).split()
    assert words.count("zzfrase") == 80
    assert "".join(w for w in words if set(w) == {"z"}) == one_long_word


def test_a_document_over_the_section_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document_sections, "MAX_SECTIONS", 2)
    text = ExtractedText(format="txt", pages=("zzuno\n\nzzdos\n\nzztres",))

    with pytest.raises(DocumentRefusedError):
        cut_sections(text, max_chars=SECTION_MAX_CHARS)


def _module_level_names(module: str) -> set[str]:
    """The names a module of the memory package assigns at its top level."""
    path = Path(document_sections.__file__).with_name(f"{module}.py")
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_the_cell_and_path_separators_are_each_defined_in_one_module() -> None:
    """The reader of a table row and its writer, the heading path and its outline: one source."""
    modules = (
        "document_office",
        "document_sections",
        "document_index",
        "document_answer",
        "document_search",
        "document_access",
    )
    defined = {name: [m for m in modules if name in _module_level_names(m)] for name in _SHARED}

    assert defined == {
        "CELL_SEPARATOR": ["document_office"],
        "PATH_JOIN": ["document_sections"],
        "_PATH_JOIN": [],
        "_SEPARATOR": [],
    }


def test_the_sections_read_the_cells_as_the_office_reader_writes_them() -> None:
    assert document_sections.CELL_SEPARATOR == document_office.CELL_SEPARATOR == "; "
    assert document_sections.PATH_JOIN == " > "


def test_the_reading_cap_and_the_note_title() -> None:
    from server.routers import transcribe  # noqa: PLC0415 - the route's helpers, tested alone

    long_text = " ".join(["palabra"] * 120)
    capped = transcribe._cap_reading(long_text)
    assert len(capped) <= 400
    assert capped.endswith("…")
    now = datetime(2026, 11, 23, 15, tzinfo=UTC)
    assert transcribe._note_title("Comprar pan y leche hoy mismo", now) == (
        "Nota del 23 de noviembre: Comprar pan y leche hoy"
    )
    assert transcribe._note_title("Pagar 3 cuentas", now) == "Nota del 23 de noviembre"


def test_a_warning_grows_its_recording_section_only_up_to_the_section_cap() -> None:
    """The answer lets «nunca» govern the rest of the paragraph, so they are kept together."""
    warning = "Nunca toques la llave del canario."
    note = " ".join([warning, *(f"Sigue el paso {n} del patio." for n in range(20))])

    sections = cut_sections(ExtractedText(format="audio", pages=(note,)), max_chars=400)

    assert sections[0].body.startswith(warning)
    assert AUDIO_SECTION_MAX_CHARS < len(sections[0].body) <= 400
    assert all(len(s.body) <= AUDIO_SECTION_MAX_CHARS for s in sections[1:])
    assert " ".join(s.body for s in sections) == note


def test_a_closing_lead_in_keeps_the_next_sentence_in_a_recording() -> None:
    lead = "El frasco azul no va en la cocina."
    following = f"Va en el estante {'alto ' * 30}del patio."

    (section,) = cut_sections(
        ExtractedText(format="audio", pages=(f"{lead} {following}",)),
        max_chars=SECTION_MAX_CHARS,
    )

    assert section.body == f"{lead} {following}"


def test_a_full_recording_section_keeps_an_exception_with_what_it_limits() -> None:
    """A warning keeps the body open up to the cap; the exception falls on the cut."""
    filler = " ".join(f"El canario número {n} canta en el patio." for n in range(10, 38))
    pair = "Dale dos cucharadas al día. Salvo si tiene fiebre."
    note = f"Nunca dejes la reja abierta de noche. {filler} {pair}"
    assert note.index("Salvo") <= SECTION_MAX_CHARS < len(note)

    bodies = [
        s.body
        for s in cut_sections(
            ExtractedText(format="audio", pages=(note,)), max_chars=SECTION_MAX_CHARS
        )
    ]

    assert " ".join(bodies) == note
    assert all(0 < len(body) <= SECTION_MAX_CHARS for body in bodies)
    assert pair in bodies[-1]


@pytest.mark.parametrize("seed", range(200))
def test_a_long_recording_keeps_each_exception_with_what_it_limits(seed: int) -> None:
    """Nothing lost or reordered; a cut falls before an exception, or after a lead-in, only when
    the whole chain around it cannot fit in one section."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible canary, not a secret
    said = (
        "El canario canta en el patio de la casa mientras amanece.",
        f"La jaula {'queda junto a la ventana del fondo y ' * 5}nada más.",
        "No la abras de noche.",
        "Nunca mezcles esas cosas.",
        "Salvo si llueve.",
        f"Pero no {'cuando el doctor canario lo haya dicho antes ni ' * 4}nunca.",
        "Excepto los domingos.",
    )
    target = rng.randint(SECTION_MAX_CHARS, 4000)
    spoken = [rng.choice(said)]
    while len(" ".join(spoken)) < target:
        spoken.append(rng.choice(said))
    note = " ".join(spoken)

    bodies = [
        s.body
        for s in cut_sections(
            ExtractedText(format="audio", pages=(note,)), max_chars=SECTION_MAX_CHARS
        )
    ]

    assert " ".join(bodies) == note
    assert all(0 < len(body) <= SECTION_MAX_CHARS for body in bodies)
    limits = [s.startswith(("Salvo", "Pero", "Excepto")) for s in spoken]
    # A link between a sentence and the next: the first governs it, or the second limits it.
    joined = [
        holds_a_marker(spoken[i - 1], LEAD_MARKERS) or limits[i] for i in range(1, len(spoken))
    ]
    cuts = set()
    done = 0
    for body in bodies[:-1]:
        done += len(body) + 1
        cuts.add(done)
    at = 0
    for index in range(1, len(spoken)):
        at += len(spoken[index - 1]) + 1
        if at not in cuts or not joined[index - 1]:
            continue
        first, last = index - 1, index
        while first and joined[first - 1]:
            first -= 1
        while last < len(spoken) - 1 and joined[last]:
            last += 1
        assert len(" ".join(spoken[first : last + 1])) > SECTION_MAX_CHARS, spoken[
            index - 1 : index + 1
        ]


@pytest.mark.parametrize("between", ["2.", "¡Ojo!", "Eso sí.", "---"])
def test_a_recording_keeps_the_exception_over_what_stands_between(between: str) -> None:
    dose = f"Dale dos cucharadas al día {'con agua tibia del hervidor ' * 6}y nada más."
    note = f"{dose} {between} Salvo si tiene fiebre."

    (section,) = cut_sections(
        ExtractedText(format="audio", pages=(note,)), max_chars=SECTION_MAX_CHARS
    )

    assert section.body == note


@pytest.mark.parametrize("seed", range(200))
def test_a_long_listed_recording_keeps_each_exception_with_what_it_limits(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - a reproducible canary, not a secret
    said = (
        "El canario canta en el patio de la casa mientras amanece.",
        f"La jaula {'queda junto a la ventana del fondo y ' * 5}nada más.",
        "Salvo si llueve.",
        "Excepto los domingos.",
    )
    between = ("2.", "12)", "¡Ojo!", "Eso sí.", "...")
    target = rng.randint(SECTION_MAX_CHARS, 3000)
    spoken = [rng.choice(said)]
    while len(" ".join(spoken)) < target:
        if rng.random() < 0.3:
            spoken.append(rng.choice(between))
        spoken.append(rng.choice(said))
    note = " ".join(spoken)

    bodies = [
        s.body
        for s in cut_sections(
            ExtractedText(format="audio", pages=(note,)), max_chars=SECTION_MAX_CHARS
        )
    ]

    assert " ".join(bodies) == note
    assert all(0 < len(body) <= SECTION_MAX_CHARS for body in bodies)
    real = [i for i, sentence in enumerate(spoken) if sentence not in between]
    offsets = [len(" ".join(spoken[:i])) + 1 if i else 0 for i in range(len(spoken))]
    cuts: list[int] = []
    for body in bodies[:-1]:
        cuts.append((cuts[-1] if cuts else 0) + len(body) + 1)
    limits = [spoken[i].startswith(("Salvo", "Excepto")) for i in real]
    for k in range(1, len(real)):
        parted = any(offsets[real[k - 1]] < cut <= offsets[real[k]] for cut in cuts)
        if not (parted and limits[k]):
            continue
        first, last = k - 1, k
        while first and (limits[first] or spoken[real[first - 1]].startswith(("Salvo", "Excepto"))):
            first -= 1
        while last < len(real) - 1 and (
            limits[last + 1] or spoken[real[last]].startswith(("Salvo", "Excepto"))
        ):
            last += 1
        chain = " ".join(spoken[real[first] : real[last] + 1])
        assert len(chain) > SECTION_MAX_CHARS, (spoken[real[k - 1]], spoken[real[k]])


def test_many_marks_before_a_limit_are_joined_in_one_pass() -> None:
    """Thousands of empty list marks took minutes when each one was joined to the next."""
    marks = ["1."] * 20_000
    text = "\n\n".join(["Dale dos.", *marks, "Salvo si llueve."])

    blocks = document_sections._paragraph_blocks(text)

    assert blocks == [
        document_sections.ROW_SEPARATOR.join(["Dale dos.", *marks, "Salvo si llueve."])
    ]
