"""The lexical key of a text: one canonical form for doses and intervals (Plan 0092 Task 9, E2).

The word index and the question read the same fold, so «500 mg», «500mg» and «quinientos
miligramos» are one key, and «c/8 h», «cada 8 horas» and «cada ocho horas» are another. The
dictionary is closed and small on purpose:

- a quantity is digits (or Spanish number words) followed by a unit, written as the digits, one
  space and the unit's short form;
- the units, their spellings and the Spanish numerals are the ones of ``server.spoken_units``,
  the one table the voice also reads: a unit the voice speaks («cinco kilómetros», «cuarenta
  grados Celsius») folds to the key of its written form («5 km», «40 °C»), and every
  abbreviation folded here («mcg», «gr», «hrs») is spoken;
- the number words go from 0 to 999 only (enough for doses and hours): «mil» and above are left
  as they are, and so is a number word with no unit after it. A word that follows a digit, «mil»
  or another number word («tres mil quinientos gramos», «veinte y cinco gramos») is never folded
  alone: the whole phrase stays prose rather than becoming a false small quantity;
- «c/» before a quantity of time (hours or minutes) is «cada»; before anything else it stays.

The fold lower-cases only what it replaces; accents elsewhere are kept, since the word index
(``unicode61 remove_diacritics 2``) ignores them. Pure: no I/O, no model, nothing logged.
"""

from __future__ import annotations

import re
from typing import Final
import unicodedata

from server.spoken_units import HUNDREDS, TENS, UNDER_THIRTY, UNITS

__all__ = ["fold_lexical", "unit_keys", "unit_phrases"]


def _plain(word: str) -> str:
    """The word lower-cased without accents, the form the dictionaries are written in."""
    decomposed = unicodedata.normalize("NFD", word)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _squash(text: str) -> str:
    """*text* lower-cased with every run of spaces as one (a unit may be two words)."""
    return " ".join(text.casefold().split())


def _pattern(spelling: str) -> str:
    """The regular expression of a unit's spelling; the space of a two-word unit is any run."""
    return r"\s+".join(map(re.escape, spelling.split()))


# Every spelling of every unit of the one table (``server.spoken_units``), as written, lower-cased
# and without accents, to its short key.
_UNITS: Final[dict[str, str]] = {
    _squash(variant): unit.key
    for unit in UNITS
    for spelling in unit.spellings
    for variant in (spelling, _plain(spelling))
}
_LONGEST_UNIT: Final = max(len(spelling.split()) for spelling in _UNITS)  # «grados Celsius»
_UNIT_ALTERNATIVES: Final = "|".join(sorted(map(_pattern, _UNITS), key=len, reverse=True))
_QUANTITY: Final = re.compile(
    rf"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*({_UNIT_ALTERNATIVES})(?!\w)", re.IGNORECASE
)
_TIME_ALTERNATIVES: Final = "|".join(
    sorted((_pattern(name) for name, key in _UNITS.items() if key in {"h", "min"}), key=len)[::-1]
)
# «c/8 h», and «c 8 h» as the question's folding leaves it (punctuation becomes a space): «cada»
# only before a number and a unit of time, so «c/5 hojas» or «Calle C/12» are not rewritten.
_EVERY: Final = re.compile(
    rf"(?<![\w/])c(?:\s*/\s*|\s+)(?=\d+\s*(?:{_TIME_ALTERNATIVES})(?!\w))", re.IGNORECASE
)
_WORD: Final = re.compile(r"[^\W_]+")
_LONGEST_NUMBER: Final = 4  # «ciento cincuenta y cinco»

# The Spanish numerals are the voice's (``server.spoken_units``), without their accents.
_UNDER_THIRTY: Final[dict[str, int]] = {_plain(word): value for word, value in UNDER_THIRTY.items()}
_TENS: Final[dict[str, int]] = {_plain(word): value for word, value in TENS.items()}
_HUNDREDS: Final[dict[str, int]] = {_plain(word): value for word, value in HUNDREDS.items()}
_ONE_TO_NINE_VALUES: Final = range(1, 10)
_ONE_TO_NINE: Final = frozenset(
    word for word, value in _UNDER_THIRTY.items() if value in _ONE_TO_NINE_VALUES
)
# Every word that can be part of a number: one that follows it is never folded on its own.
_NUMBER_PARTS: Final = frozenset(["mil", *_UNDER_THIRTY, *_TENS, *_HUNDREDS])


def _parse_number(words: list[str]) -> tuple[int, int] | None:
    """The value and word count of the Spanish number (0 to 999) that opens *words*, if any."""
    total = 0
    used = 0
    if words[:1] == ["cien"]:  # «cien» is exactly 100; «ciento» is the one that goes on
        return 100, 1
    if words and words[0] in _HUNDREDS:
        total, used = _HUNDREDS[words[0]], 1
    rest = words[used:]
    if rest and rest[0] in _UNDER_THIRTY:
        total, used = total + _UNDER_THIRTY[rest[0]], used + 1
    elif rest and rest[0] in _TENS:
        total, used = total + _TENS[rest[0]], used + 1
        if rest[1:2] == ["y"] and rest[2:3] and rest[2] in _ONE_TO_NINE:
            total, used = total + _UNDER_THIRTY[rest[2]], used + 2
    return (total, used) if used else None


def _unit_length(words: list[str], index: int) -> int:
    """How many words the unit that opens at *index* has (0 when none does): «grados Celsius» is 2."""
    for length in range(_LONGEST_UNIT, 0, -1):
        phrase = words[index : index + length]
        if len(phrase) == length and " ".join(phrase) in _UNITS:
            return length
    return 0


def _continues_a_number(keys: list[str], index: int) -> bool:
    """Whether the word at *index* follows a digit, «mil», a number word or «y» after one.

    Such a word belongs to a number this fold does not read («tres mil quinientos», «veinte y
    cinco»), so folding only its tail would write a false small quantity.
    """
    if index == 0:
        return False
    before = keys[index - 1]
    if before == "y":
        return index > 1 and keys[index - 2] in _NUMBER_PARTS
    return before in _NUMBER_PARTS or before.isdigit()


def _numbers_before_units(text: str) -> str:
    """Write as digits the number words that a unit follows; the rest stays as it is."""
    found = list(_WORD.finditer(text))
    keys = [_plain(match.group()) for match in found]
    pieces: list[str] = []
    cursor = 0
    index = 0
    while index < len(found):
        parsed = _parse_number(keys[index : index + _LONGEST_NUMBER])
        if parsed is None:
            index += 1
            continue
        value, count = parsed
        unit = index + count
        spaced = all(
            not text[found[k].end() : found[k + 1].start()].strip()
            for k in range(index, min(unit, len(found) - 1))
        )
        if (
            unit < len(found)
            and _unit_length(keys, unit)
            and spaced
            and not _continues_a_number(keys, index)
        ):
            pieces.append(text[cursor : found[index].start()])
            pieces.append(str(value))
            cursor = found[unit - 1].end()
        index = unit
    pieces.append(text[cursor:])
    return "".join(pieces)


def fold_lexical(text: str) -> str:
    """Return *text* with its quantities and intervals in their canonical lexical form.

    «500mg», «500 mg» and «quinientos miligramos» become «500 mg»; «c/8h», «cada 8 horas» and
    «cada ocho horas» become «cada 8 h». Spanish number words go from 0 to 999 only; a number
    word with no known unit after it, and any number from 1000, is left as it is.

    Args:
        text: A section body, or a question.

    Returns:
        The folded text; everything that is not a quantity or an interval is unchanged.
    """
    digits = _numbers_before_units(text)
    every = _EVERY.sub("cada ", digits)
    return _QUANTITY.sub(lambda m: f"{m.group(1)} {_UNITS[_squash(m.group(2))]}", every)


def unit_phrases(text: str) -> tuple[tuple[str, str], ...]:
    """Return each unit of *text* that is spelled long, as ``(its words, its short form)``.

    The words are the unit's alone, lower-cased without accents («grados celsius», «°C»). A word
    that already is its key («mg», «min») is not listed.

    Args:
        text: A question.

    Returns:
        The pairs in order of appearance; empty when the text has no long unit.
    """
    found: list[tuple[str, str]] = []
    words = [_plain(match.group()) for match in _WORD.finditer(text)]
    index = 0
    while index < len(words):
        length = _unit_length(words, index)
        phrase = " ".join(words[index : index + length])
        if length and _UNITS[phrase] != phrase:
            found.append((phrase, _UNITS[phrase]))
        index += max(length, 1)
    return tuple(found)


def unit_keys(text: str) -> tuple[str, ...]:
    """Return the short form of each unit word of *text* that is spelled long, in order.

    A body folds «diez minutos» into «10 min», so a question that asks «cuántos minutos» with no
    number would no longer meet it by its words: the search adds these keys to the question's
    terms. A word that already is its key («mg», «min») adds nothing.

    Args:
        text: A question.

    Returns:
        The distinct keys, in order of first appearance; empty when the text has no long unit.
    """
    return tuple(dict.fromkeys(key for _, key in unit_phrases(text)))
