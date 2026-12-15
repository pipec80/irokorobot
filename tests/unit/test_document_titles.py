"""The review's suggestions: titles from a file name, folded titles, dates, and the one sanitizer.

Plan 0093 Task 7 (D-25, D-30, D-33, threat T2 and T5). Canary names and texts only: a hostile name
carries terminal escapes, bidirectional overrides and zero-width characters, and none of them may
reach the screen of ``iroko-admin``.
"""

from __future__ import annotations

from datetime import date
import unicodedata

import pytest
from server.memory import document_titles as titles

pytestmark = pytest.mark.unit


# --- the title a file name suggests (D-25, D-33) -----------------------------------------------


@pytest.mark.parametrize(
    "name, title",
    [
        ("informe canario.pdf", "informe canario"),
        ("informe-canario.pdf", "informe canario"),
        ("informe_canario_1.pdf", "informe canario 1"),
        ("informe canario (1).pdf", "informe canario 1"),
        ("informe canario - copia.pdf", "informe canario 2"),
        ("informe canario - copia (2).pdf", "informe canario 3"),
        ("Copia de informe canario.pdf", "informe canario 2"),
        ("Copia (2) de informe canario.pdf", "informe canario 3"),
        ("informe canario - Copy.pdf", "informe canario 2"),
        ("informe canario - Copy (3).pdf", "informe canario 4"),
        ("Copy of informe canario.pdf", "informe canario 2"),
        ("Epicrisis__canaria  final.docx", "Epicrisis canaria final"),
        ("informe canario", "informe canario"),
    ],
)
def test_a_file_name_suggests_its_base_plus_a_number(name: str, title: str) -> None:
    assert titles.suggest_title(name) == title


def test_the_copy_marks_leave_the_base_the_stored_title_would_have() -> None:
    bases = {
        titles.read_file_name(name).base
        for name in (
            "informe canario.pdf",
            "informe canario (1).pdf",
            "informe canario - copia.pdf",
            "Copia de informe canario.pdf",
            "Copia de informe canario (1).pdf",
            "informe canario (1) - copia.pdf",
            "informe canario - copia - copia.pdf",
        )
    }

    assert bases == {"informe canario"}


@pytest.mark.parametrize(
    "name, title",
    [
        ("Copia de informe canario (1).pdf", "informe canario 2"),
        ("informe canario (1) - copia.pdf", "informe canario 2"),
        ("Copy of informe canario (2).pdf", "informe canario 2"),
        ("informe canario (3) - Copy (2).pdf", "informe canario 3"),
        ("informe canario - copia - copia.pdf", "informe canario 3"),
        ("informe canario - copia (2) - copia.pdf", "informe canario 3"),
        ("informe canario - copia - copia - copia.pdf", "informe canario 4"),
    ],
)
def test_a_copy_mark_beside_a_browser_number_leaves_the_plain_base(name: str, title: str) -> None:
    assert titles.suggest_title(name) == title


def test_a_word_copia_inside_a_real_title_is_not_a_copy_mark() -> None:
    assert titles.suggest_title("resumen copia fiel.pdf") == "resumen copia fiel"


def test_a_name_with_nothing_printable_left_suggests_the_default_title() -> None:
    assert titles.suggest_title("\u200b\u202e.pdf") == titles.DEFAULT_TITLE


def test_a_suggested_title_never_passes_the_schema_length() -> None:
    assert len(titles.suggest_title("a" * 250 + ".pdf")) == titles.MAX_TITLE


# --- the one sanitizer (T2) --------------------------------------------------------------------


@pytest.mark.parametrize(
    "hostile, shown",
    [
        ("\x1b[31mrojo\x1b[0m", "rojo"),  # a CSI colour sequence
        ("\x1b]52;c;ZXZpbA==\x07hola", "hola"),  # an OSC clipboard write, BEL-terminated
        ("\x1b]0;titulo falso\x1b\\hola", "hola"),  # an OSC, ST-terminated
        ("\x1b]52;c;ZXZpbA== sin fin", ""),  # an OSC that never ends takes the rest
        ("\u202eatad\u202c", "atad"),  # bidirectional override and pop
        ("\u2066a\u2069\u200e\u200f", "a"),  # isolates and marks
        ("in\u200bvi\u2060si\ufeffble", "invisible"),  # zero-width and word joiner
        ("a\x07b\x08c\x00d", "abcd"),  # C0 controls
        ("a\x9bb\x85c", "ab c"),  # C1: CSI is dropped, NEL is a space
        ("uno\ndos\ttres\r\ncuatro", "uno dos tres cuatro"),  # line breaks and tabs are spaces
        ("uno\u2028dos\u2029tres", "uno dos tres"),
        ("  muchos    espacios  ", "muchos espacios"),
    ],
)
def test_every_class_of_hostile_character_is_gone_before_anything_is_printed(
    hostile: str, shown: str
) -> None:
    assert titles.printable(hostile, 200) == shown


def test_the_sanitizer_leaves_nothing_of_the_control_categories() -> None:
    every_control = "".join(chr(code) for code in range(0x20)) + "".join(
        chr(code) for code in range(0x7F, 0xA0)
    )

    shown = titles.printable(f"a{every_control}b", 50)

    assert not any(unicodedata.category(character).startswith("C") for character in shown)
    assert shown.replace(" ", "") == "ab"


def test_the_sanitizer_caps_the_length() -> None:
    assert titles.printable("palabra " * 50, 20) == ("palabra " * 3)[:20].strip()
    assert len(titles.printable("x" * 500, 100)) == 100


def test_a_hostile_file_name_suggests_a_printable_title() -> None:
    hostile = "\x1b[2J\x1b]52;c;ZXZpbA==\x07\u202einforme\u200b canario.pdf"

    suggested = titles.suggest_title(hostile)

    assert suggested == "informe canario"


# --- folding a title (T5) ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "other",
    [
        "Informe  Canario",
        "INFORME CANARIO",
        "informe\u200b canario",
        "informe\u202e canario",
        "\uff49\uff4e\uff46\uff4f\uff52\uff4d\uff45 \uff43\uff41\uff4e\uff41\uff52\uff49\uff4f",  # full-width letters, NFKC
        "\x1b[1minforme canario\x1b[0m",
    ],
)
def test_titles_that_look_alike_fold_equal(other: str) -> None:
    assert titles.fold(other) == titles.fold("informe canario")


def test_accents_fold_away_and_different_words_do_not() -> None:
    assert titles.fold("Épicrisis canaria") == titles.fold("epicrisis canaria")
    assert titles.fold("epicrisis canaria") != titles.fold("epicrisis canarios")


def test_a_title_of_only_invisible_characters_cleans_to_nothing() -> None:
    assert titles.clean_title("\u200b\u202e \x1b[0m\t") == ""


def test_a_typed_title_is_cleaned_but_not_cut() -> None:
    assert titles.clean_title("  Informe\u200b  canario ") == "Informe canario"
    assert len(titles.clean_title("x" * 300)) == 300  # the caller refuses it, it is not cut


# --- a free title (D-25) -----------------------------------------------------------------------


def test_a_title_nobody_holds_is_kept() -> None:
    assert titles.free_title("informe canario", frozenset(), None) == "informe canario"


def test_a_title_that_collides_takes_the_document_date() -> None:
    taken = frozenset({titles.fold("informe canario")})

    free = titles.free_title("informe canario", taken, date(2026, 3, 3))

    assert free == "informe canario, 3 de marzo de 2026"


def test_a_title_that_collides_without_a_date_takes_the_next_free_number() -> None:
    taken = frozenset({titles.fold("informe canario"), titles.fold("informe canario 2")})

    assert titles.free_title("informe canario", taken, None) == "informe canario 3"


def test_a_title_with_its_date_taken_too_falls_back_to_a_number() -> None:
    taken = frozenset(
        {titles.fold("informe canario"), titles.fold("informe canario, 3 de marzo de 2026")}
    )

    assert titles.free_title("informe canario", taken, date(2026, 3, 3)) == "informe canario 2"


def test_a_free_title_is_cut_to_the_schema_length() -> None:
    long = "x" * titles.MAX_TITLE
    taken = frozenset({titles.fold(long)})

    free = titles.free_title(long, taken, None)

    assert len(free) <= titles.MAX_TITLE
    assert titles.fold(free) not in taken


# --- the document date (D-30) ------------------------------------------------------------------


@pytest.mark.parametrize(
    "page, found",
    [
        ("Informe del 3 de marzo de 2026, servicio canario.", date(2026, 3, 3)),
        ("Fecha: 03/03/2026", date(2026, 3, 3)),
        ("Fecha: 03-03-2026", date(2026, 3, 3)),
        ("Emitido el 12 de Diciembre del 2025.", date(2025, 12, 12)),
        ("Fecha: 3/3/2026", date(2026, 3, 3)),
    ],
)
def test_the_three_patterns_of_d30_suggest_a_date(page: str, found: date) -> None:
    assert titles.suggest_date([page]) == found


def test_only_the_first_two_pages_are_read_and_the_first_date_wins() -> None:
    pages = ["sin fecha aqui", "ingreso 5 de abril de 2026 y alta 9 de abril de 2026", "1/1/2020"]

    assert titles.suggest_date(pages) == date(2026, 4, 5)
    assert titles.suggest_date(["nada", "nada", "7 de mayo de 2026"]) is None


@pytest.mark.parametrize(
    "page",
    [
        "31 de febrero de 2026",
        "13/13/2026",
        "00/01/2026",
        "1 de marzo de 1500",
        "teléfono 1234/5/2026",
    ],
)
def test_a_date_that_does_not_exist_or_is_not_a_date_is_not_suggested(page: str) -> None:
    assert titles.suggest_date([page]) is None


def test_a_typed_date_takes_the_same_forms_and_the_iso_one() -> None:
    expected = date(2026, 3, 3)

    for typed in ("3 de marzo de 2026", "03/03/2026", "03-03-2026", "2026-03-03", " 3/3/2026 "):
        assert titles.parse_date(typed) == expected
    assert titles.parse_date("mañana") is None
    assert titles.parse_date("") is None


def test_a_date_is_worded_the_way_a_question_can_say_it() -> None:
    assert titles.spanish_date(date(2026, 3, 3)) == "3 de marzo de 2026"
    assert titles.spanish_date(date(2025, 12, 31)) == "31 de diciembre de 2025"


def test_a_flood_of_combining_marks_keeps_at_most_two_per_base_character() -> None:
    """SEC-M5: the cap is in code points, so a stack of marks must not grow a column on the screen."""
    acute = chr(0x0301)
    flood = "a" + acute * 500 + "b" + acute * 3 + "c"

    shown = titles.printable(flood, 80)

    assert shown == "a" + acute * 2 + "b" + acute * 2 + "c"
    assert titles.clean_title(flood) == shown


def test_a_name_with_ordinary_accents_is_left_as_it_is() -> None:
    assert titles.printable("Epicrisis de Niño y mamá (é)", 80) == ("Epicrisis de Niño y mamá (é)")


# --- the one question about the document date (the review and ``docs replace`` ask it) ----------


def test_the_date_prompt_shows_the_suggestion_or_no_date() -> None:
    assert "[3 de marzo de 2026]" in titles.day_prompt(date(2026, 3, 3))
    assert f"[{titles.NO_DATE}]" in titles.day_prompt(None)
    assert f"«{titles.NO_DATE}»" in titles.day_prompt(None)


@pytest.mark.parametrize(
    "answer, suggested, expected",
    [
        ("", date(2026, 3, 3), (True, date(2026, 3, 3))),
        ("   ", None, (True, None)),
        ("Sin Fecha", date(2026, 3, 3), (True, None)),
        ("5 de abril de 2026", None, (True, date(2026, 4, 5))),
        ("2026-04-05", date(2026, 3, 3), (True, date(2026, 4, 5))),
        ("ayer a la tarde", date(2026, 3, 3), (False, None)),
        ("31/02/2026", None, (False, None)),
    ],
)
def test_a_typed_date_is_read_or_refused(
    answer: str, suggested: date | None, expected: tuple[bool, date | None]
) -> None:
    assert titles.read_day(answer, suggested) == expected
