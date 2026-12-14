"""What the review suggests from a file: a title, a free title, a date; and the one sanitizer.

Plan 0093 Task 7 (D-25, D-30, D-33, threats T2 and T5). Pure: no database, no clock, no log.

``printable`` is the one gate every string that comes from a file passes before ``iroko-admin``
prints it: a name, a title, a preview line, a date. It removes terminal escape sequences (CSI and
OSC, so a hostile name cannot colour the screen, fake a prompt or write the clipboard), every C0, C1
and format control (bidirectional overrides, zero-width characters), turns line breaks and tabs
into spaces and caps the length. ``fold`` is the comparison of titles: the same sanitizer, then NFKC,
case and accents, so two titles that look alike are one.

``suggest_title`` reads a file name the way people and Windows make it: separators are spaces, the
extension goes, a trailing number stays («informe (1)» is «informe 1»), and a copy mark («informe -
copia», «Copia de informe», «informe - Copy (2)») is the base plus a number. ``read_file_name``
gives the base alone, which a stored title can equal (a version candidate, D-33). ``free_title`` is
the title a collision leaves (the document date, else the next number). ``suggest_date`` finds the
three patterns of D-30 on the first two pages; ``parse_date`` reads what the owner types.
``day_prompt`` and ``read_day`` are the one question about the document date that the review and
``docs replace`` both ask.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
from typing import TYPE_CHECKING, Final
import unicodedata

from server.memory.document_inbox_files import FALLBACK_NAME
from server.memory.normalize import MONTHS

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

__all__ = [
    "BAD_DATE",
    "DEFAULT_TITLE",
    "MAX_TITLE",
    "NO_DATE",
    "FileTitle",
    "clean_title",
    "day_prompt",
    "fold",
    "free_title",
    "parse_date",
    "printable",
    "read_day",
    "read_file_name",
    "spanish_date",
    "suggest_date",
    "suggest_title",
]

#: The longest title the schema holds (``document_jobs.title``, ``document_sources.title``).
MAX_TITLE: Final = 120
#: The title of a name with nothing printable left.
DEFAULT_TITLE: Final = FALLBACK_NAME
#: Pages searched for the document date (D-30).
DATE_PAGES: Final = 2
#: What the owner types to say a document has no date, and the line said for an answer that is none.
NO_DATE: Final = "sin fecha"
BAD_DATE: Final = "No entendí la fecha: escribe 3 de marzo de 2026, 03/03/2026 o «sin fecha»."

_MIN_YEAR: Final = 1900
_MAX_YEAR: Final = 2100
_MONTHS: Final = MONTHS  # the one list of month names in ``memory/`` (``normalize``)
_MAX_EXTENSION: Final = 8
_MAX_MARKS: Final = 2
_MARK_CATEGORIES: Final = frozenset({"Mn", "Mc", "Me"})
_FIRST_COPY: Final = 2

# A terminal escape: an OSC (up to its BEL or ST, or the end of the text), a CSI, or a two-character one.
_ESCAPES: Final = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]"
)
# «Copia de X», «Copia (2) de X», «Copy of X».
_COPY_PREFIX: Final = re.compile(r"^(?:copia|copy)(?:\s*\((\d+)\))?\s+(?:de|of)\s+", re.IGNORECASE)
# «X - copia», «X - copia (2)», «X - Copy», «X_copia»: Windows and people's marks.
_COPY_SUFFIX: Final = re.compile(
    r"(?:\s+[-\u2013]\s*|_)(?:copia|copy)(?:\s*\((\d+)\))?$", re.IGNORECASE
)
# «X (1)»: a browser's duplicate, kept as the number.
_NUMBER_SUFFIX: Final = re.compile(r"\s*\((\d+)\)$")
_WORDED_DATE: Final = re.compile(
    rf"(?<!\d)(\d{{1,2}})\s+de\s+({'|'.join(_MONTHS)})\s+(?:de|del)?\s*(\d{{4}})(?!\d)",
    re.IGNORECASE,
)
_NUMERIC_DATE: Final = re.compile(r"(?<!\d)(\d{1,2})[/-](\d{1,2})[/-](\d{4})(?!\d)")
_ISO_DATE: Final = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _strip(text: str) -> str:
    """*text* with escapes and controls gone and every run of white space one space, uncut."""
    spaced = "".join(
        " " if character.isspace() else character for character in _ESCAPES.sub("", text)
    )
    kept = "".join(c for c in spaced if not unicodedata.category(c).startswith("C"))
    return _cap_marks(" ".join(kept.split()))


def _cap_marks(text: str) -> str:
    """*text* with at most ``_MAX_MARKS`` combining marks after each base character (SEC-M5).

    The cut to a length counts code points, and a long run of marks piles up on one cell, drawn as
    a tall stack over the lines above; two marks cover every real language of the household.
    """
    kept: list[str] = []
    run = 0
    for character in text:
        if unicodedata.category(character) in _MARK_CATEGORIES:
            run += 1
            if run > _MAX_MARKS:
                continue
        else:
            run = 0
        kept.append(character)
    return "".join(kept)


def printable(text: str, limit: int) -> str:
    """The text of a file made safe to print: no escape, no control, one line, at most *limit*.

    Args:
        text: A name, title, line or date that came from a file.
        limit: The most characters kept.

    Returns:
        The sanitized, cut and trimmed text; empty when nothing printable was in it.
    """
    return _strip(text)[:limit].strip()


def clean_title(raw: str) -> str:
    """A typed or suggested title, sanitized and not cut (empty when nothing printable is left)."""
    return _strip(raw)


def fold(text: str) -> str:
    """The comparison form of a title: sanitized, NFKC, case-folded, accents removed.

    Two titles that fold equal are the same title for the owner (T5).
    """
    decomposed = unicodedata.normalize(
        "NFD", unicodedata.normalize("NFKC", _strip(text)).casefold()
    )
    return _strip("".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


@dataclass(frozen=True)
class FileTitle:
    """A file name read for its title; ``repr`` shows nothing of the name.

    Attributes:
        base: The name without extension, copy marks and separators.
        number: The copy or duplicate number the name carried, or ``None``.
    """

    base: str
    number: int | None = None

    @property
    def title(self) -> str:
        """The base, plus its number when it had one (``suggest_title`` cuts it to the schema)."""
        return f"{self.base} {self.number}" if self.number else self.base

    def __repr__(self) -> str:
        """Hide the name: a base is the owner's personal text."""
        return "FileTitle()"


def _stem(name: str) -> str:
    """The name without its extension (the last ``.`` and up to eight letters or digits)."""
    stem, dot, extension = name.rpartition(".")
    return stem if dot and extension.isalnum() and len(extension) <= _MAX_EXTENSION else name


def _copy_number(digits: str | None) -> int:
    """The number a copy mark stands for: the second one, or one past its own ``(N)``."""
    return _FIRST_COPY if digits is None else int(digits) + 1


def _strip_copy_suffixes(stem: str) -> tuple[int, str]:
    """Take every trailing copy mark off *stem* («X - copia - copia»); the number counts the marks."""
    number = 0
    while suffix := _COPY_SUFFIX.search(stem):
        mark = _copy_number(suffix.group(1))
        number = mark if number == 0 else number + 1
        stem = stem[: suffix.start()]
    return number, stem


def read_file_name(file_name: str) -> FileTitle:
    """Read a file name's base and number (D-25, D-33).

    Args:
        file_name: The name as the intake kept it, extension included.

    Returns:
        The base and the number; the base is ``DEFAULT_TITLE`` when nothing printable is left.
    """
    stem = _strip(_stem(file_name))
    number: int | None = None
    if prefix := _COPY_PREFIX.match(stem):
        number, stem = _copy_number(prefix.group(1)), stem[prefix.end() :]
    elif _COPY_SUFFIX.search(stem):
        number, stem = _strip_copy_suffixes(stem)
    elif duplicate := _NUMBER_SUFFIX.search(stem):
        number, stem = int(duplicate.group(1)), stem[: duplicate.start()]
    stem = _NUMBER_SUFFIX.sub("", stem) if number is not None else stem  # «X (1) - copia»
    base = _strip(stem.replace("_", " ").replace("-", " "))
    return FileTitle(base=base or DEFAULT_TITLE, number=number)


def suggest_title(file_name: str) -> str:
    """The title a file name suggests, at most ``MAX_TITLE`` characters (D-25, D-33)."""
    return read_file_name(file_name).title[:MAX_TITLE].strip()


def spanish_date(day: date) -> str:
    """A day as a question says it: «3 de marzo de 2026»."""
    return f"{day.day} de {_MONTHS[day.month - 1]} de {day.year}"


def _fit(title: str, suffix: str) -> str:
    """*title* plus *suffix*, the title cut so the whole stays within ``MAX_TITLE``."""
    return title[: MAX_TITLE - len(suffix)].rstrip() + suffix


def free_title(title: str, taken: Collection[str], day: date | None) -> str:
    """A title no stored or approved one folds equal to (D-25).

    Args:
        title: The wanted title.
        taken: The folded titles already held (``fold``).
        day: The document date, or ``None``.

    Returns:
        *title* when it is free; else with the document date («título, 3 de marzo de 2026»); else
        with the next free number.
    """
    first = _fit(title, "")
    if fold(first) not in taken:
        return first
    if day is not None:
        dated = _fit(title, f", {spanish_date(day)}")
        if fold(dated) not in taken:
            return dated
    number = _FIRST_COPY
    while fold(numbered := _fit(title, f" {number}")) in taken:
        number += 1
    return numbered


def _valid(year: int, month: int, day: int) -> date | None:
    """The date, or ``None`` when it does not exist or the year is implausible."""
    if not _MIN_YEAR <= year <= _MAX_YEAR:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _dates_in(text: str) -> list[tuple[int, int, date]]:
    """Every date of the three patterns in *text*, as ``(start, end, date)``, earliest first."""
    candidates = [
        (match, _valid(int(match[3]), _MONTHS.index(match[2].lower()) + 1, int(match[1])))
        for match in _WORDED_DATE.finditer(text)
    ] + [
        (match, _valid(int(match[3]), int(match[2]), int(match[1])))
        for match in _NUMERIC_DATE.finditer(text)
    ]
    return sorted((match.start(), match.end(), day) for match, day in candidates if day is not None)


def suggest_date(pages: Sequence[str]) -> date | None:
    """The first date of D-30's patterns on the first two pages, or ``None``.

    Day first («03/03/2026» is the third of March). A date that does not exist, or whose year is
    not between 1900 and 2100, is skipped.
    """
    for page in pages[:DATE_PAGES]:
        if dates := _dates_in(page):
            return dates[0][2]
    return None


def parse_date(typed: str) -> date | None:
    """Read a date the owner typed: D-30's forms or ``YYYY-MM-DD``; ``None`` if it is none."""
    text = typed.strip()
    if iso := _ISO_DATE.fullmatch(text):
        return _valid(int(iso[1]), int(iso[2]), int(iso[3]))
    dates = _dates_in(text)
    return dates[0][2] if len(dates) == 1 and dates[0][:2] == (0, len(text)) else None


def day_prompt(suggested: date | None) -> str:
    """The question about the document date, with the suggestion (or «sin fecha») in brackets."""
    shown = NO_DATE if suggested is None else spanish_date(suggested)
    return f"Fecha del documento [{shown}] (Enter acepta, otra fecha o «{NO_DATE}»): "


def read_day(raw: str, suggested: date | None) -> tuple[bool, date | None]:
    """Read the answer to ``day_prompt``: ``(understood, day)``.

    Enter takes the suggestion, «sin fecha» means none, anything else must be a date
    ``parse_date`` reads; ``(False, None)`` is an answer that is none of those.
    """
    answer = raw.strip()
    if not answer:
        return True, suggested
    if answer.lower() == NO_DATE:
        return True, None
    typed = parse_date(answer)
    return typed is not None, typed
