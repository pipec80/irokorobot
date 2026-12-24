"""Read a laboratory result line: its value and the range printed beside it (Plan 0096, ADR 0044).

«Glucosa 92 mg/dL 70 - 99» is said «Glucosa: 92 mg/dL; el examen indica de 70 a 99»
(``document_answer.read_result``). The robot never says whether a value is good, bad, high or low: the mark the laboratory printed («*», «H»,
«Alto») is left out and nothing takes its place. The row is closed (a name, one value, a unit of
laboratories, one mark at most, one range at most), so a line with anything else, such as the
previous result beside the new one («Glucosa 92 88 70-99»), is no result and stays as written.
Pure: no I/O, no model, nothing logged; every number said is a substring of the line.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Final

from server.text_keys import normalize_spanish

__all__ = ["ExamResult", "parse_result"]

_NAME_MAX_CHARS: Final = 60
_NUMBER: Final = r"\d+(?:[.,]\d+)?"
# The units a laboratory prints. «mg», «ml» or «g» alone are a dose or a recipe, never a result.
_UNIT: Final = (
    r"(?i:[mµμunp]g/dl|mcg/dl|g/dl|[mµμunp]?g/l|mcg/l|[mµμunp]g/ml|mcg/ml"
    r"|[mµμunp]?mol/l|meq/l|[mµμu]?(?:ui|iu|u)/m?l"
    r"|ml/min|mm/h|mm/hr|/mm[3³]|/[µμu]l|fl|pg|%)"
)
# A letter or a sign beside the value, as laboratories mark one out of its range. Never said.
_MARK: Final = r"(?:\*+|[↑↓]|\(?(?:HH?|LL?|A|B)\)?|(?i:\(?(?:alto|bajo|normal)\)?))"
_LIMITS: Final = (
    rf"(?:(?:de )?(?P<low>{_NUMBER}) ?(?:[-\u2013\u2014]|a) ?(?P<high>{_NUMBER})"
    rf"|(?i:hasta) (?P<up_to>{_NUMBER})"
    rf"|(?:<|(?i:menos de)) ?(?P<below>{_NUMBER})"
    rf"|(?:>|(?i:m[aá]s de)) ?(?P<above>{_NUMBER}))"
)
# The words of a name begin with a letter («Vitamina B12»), so a second value is never one.
# A space or «:» stands before the value: «Glucosa105» would be split into «Glucosa10» and «5».
_ROW: Final = re.compile(
    rf"(?P<name>[^\W\d_][\w-]*(?: \(?[^\W\d_][\w-]*\)?)*)(?: ?: ?| )(?P<value>{_NUMBER}) ?(?P<unit>{_UNIT})"
    rf"(?: (?P<mark>{_MARK}))?(?: [(\[]?{_LIMITS}(?: ?(?P<unit_again>{_UNIT}))?[)\]]?)?(?: {_MARK})?\.?"
)
_DAY_OR_MONTH: Final = re.compile(r"0\d")
_YEAR: Final = re.compile(r"(?:19|20)\d\d")
_MONTHS: Final = 12
# A name with one of these is a sentence («No superar 200 mg/dL», «su glucosa es 95 mg/dL») or
# would judge the value («Colesterol alto 240 mg/dL»).
_NOT_IN_A_NAME: Final = frozenset(
    [
        "no",
        "nunca",
        "sin",
        "mayor",
        "mayores",
        "menor",
        "menores",
        "mas",
        "menos",
        "sobre",
        "hasta",
        "desde",
        "superar",
        "supera",
        "es",
        "son",
        "era",
        "fue",
        "salio",
        "esta",
        "estaba",
        "dio",
        "marco",
        "tiene",
        "tenia",
        "que",
        "si",
        "alto",
        "alta",
        "altos",
        "altas",
        "bajo",
        "baja",
        "bajos",
        "bajas",
        "normal",
        "normales",
        "elevado",
        "elevada",
        "h",
        "l",
    ]
)
_NOT_AT_ITS_END: Final = frozenset(
    ["de", "del", "en", "a", "con", "la", "el", "los", "las", "y", "o", "por", "para"]
)


_FIELDS: Final = ("name", "value", "unit", "low", "high", "up_to", "below", "above")


def _is_a_name(name: str) -> bool:
    """Whether *name* names what was measured: short, no word of a sentence nor of a judgment."""
    words = normalize_spanish(name).split()
    return (
        len(name) <= _NAME_MAX_CHARS
        and bool(words)
        and not _NOT_IN_A_NAME & set(words)
        and words[-1] not in _NOT_AT_ITS_END
    )


def _is_a_date(low: str, high: str) -> bool:
    """Whether «low - high» reads as a day and month or a month and year, not as two limits."""
    return bool(_DAY_OR_MONTH.match(low) or _DAY_OR_MONTH.match(high)) or (
        low.isdigit() and 1 <= int(low) <= _MONTHS and _YEAR.fullmatch(high) is not None
    )


def _amount(number: str) -> float:
    return float(number.replace(",", "."))


@dataclass(frozen=True)
class ExamResult:
    """One result as printed; the words around its numbers are ``document_answer.read_result``'s.

    Attributes:
        name: What was measured. Hidden from ``repr``, like every value: it is health data.
        value: The value, as written.
        unit: Its unit, as written.
        low: The lower limit of a range «a - b», with ``high``.
        high: The upper limit of a range «a - b».
        up_to: The limit of «hasta b».
        below: The limit of «< b».
        above: The limit of «> a».
    """

    name: str = field(repr=False)
    value: str = field(repr=False)
    unit: str = field(repr=False)
    low: str | None = field(default=None, repr=False)
    high: str | None = field(default=None, repr=False)
    up_to: str | None = field(default=None, repr=False)
    below: str | None = field(default=None, repr=False)
    above: str | None = field(default=None, repr=False)


def parse_result(line: str) -> ExamResult | None:
    """Read a laboratory result and the range printed on its own line.

    Args:
        line: One line of a document, as written.

    Returns:
        The result (no limit when the line prints no range), or ``None`` when the line is
        anything but one result: no unit of a laboratory, a second value, a range in another
        unit, a date («12-03», «03-12», «12-2025») or a range that may be only the men's («H 13 - 17»).
    """
    row = _ROW.fullmatch(" ".join(line.split()))
    if row is None or not _is_a_name(row["name"]):
        return None
    if (again := row["unit_again"]) and again.lower() != row["unit"].lower():
        return None
    limits = [row[key] for key in _FIELDS[3:] if row[key]]
    # «H 13 - 17» is the men's range or a mark, and nobody can tell which.
    if limits and (row["mark"] or "").strip("()") == "H":
        return None
    if row["low"] and (_is_a_date(*limits) or _amount(row["low"]) >= _amount(row["high"])):
        return None
    return ExamResult(**{key: row[key] for key in _FIELDS})
