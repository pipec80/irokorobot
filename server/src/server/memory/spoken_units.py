"""Units and abbreviations in words, before the voice (Plan 0092, ADR 0043 decision 5).

A closed dictionary: «Tome 500 mg c/8 h VO» is spoken «Tome quinientos miligramos cada ocho horas
por vía oral» and «$12.345» is spoken in pesos. Only the string handed to the voice changes; the
stored and quoted text stays as written. Pure: no I/O, no model, nothing logged.

The dictionary is closed on purpose and covers what the canaries need: the units ``mg``, ``g``,
``kg``, ``ml``, ``l``, ``h``, ``min``, ``km`` and ``°C`` after a whole number, ``c/N h`` («cada N
horas»), ``$`` before a whole amount, and the routes ``VO``, ``IM`` and ``IV`` right after a dose
(so «Tomo IV» stays as written). A decimal («2,5 mg»), a number above 999 999 and any other unit
are left exactly as written, and so is anything that a rendering could turn into another meaning
(a signed number, a range, a ratio, a fraction, a product, a number grouped by a space, another
currency): when in doubt the whole expression stays as written. No text is changed that the
dictionary does not name.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Final

__all__ = ["MAX_SPOKEN_NUMBER", "number_words", "render_spoken"]

#: The largest number put in words (a larger one stays in digits).
MAX_SPOKEN_NUMBER: Final = 999_999
_ONES: Final = ("cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve")
_TEENS: Final = (
    "diez",
    "once",
    "doce",
    "trece",
    "catorce",
    "quince",
    "dieciséis",
    "diecisiete",
    "dieciocho",
    "diecinueve",
)
_TWENTIES: Final = (
    "veinte",
    "veintiuno",
    "veintidós",
    "veintitrés",
    "veinticuatro",
    "veinticinco",
    "veintiséis",
    "veintisiete",
    "veintiocho",
    "veintinueve",
)
_TENS: Final = {
    3: "treinta",
    4: "cuarenta",
    5: "cincuenta",
    6: "sesenta",
    7: "setenta",
    8: "ochenta",
    9: "noventa",
}
_HUNDREDS: Final = {
    1: "ciento",
    2: "doscientos",
    3: "trescientos",
    4: "cuatrocientos",
    5: "quinientos",
    6: "seiscientos",
    7: "setecientos",
    8: "ochocientos",
    9: "novecientos",
}
_ONE_MASCULINE: Final = "un"
_ONE_FEMININE: Final = "una"
_TWENTY_ONE_STEM: Final = "veinti"
_THOUSAND: Final = "mil"
_PER_THOUSAND: Final = 1000
_PER_HUNDRED: Final = 100
_PER_TEN: Final = 10
_TWENTY: Final = 20
_THIRTY: Final = 30


@dataclass(frozen=True)
class _Unit:
    """How a unit is spoken: its singular and plural, and whether its noun is feminine."""

    singular: str
    plural: str
    feminine: bool = False


_UNITS: Final = {
    "mg": _Unit("miligramo", "miligramos"),
    "kg": _Unit("kilogramo", "kilogramos"),
    "g": _Unit("gramo", "gramos"),
    "ml": _Unit("mililitro", "mililitros"),
    "l": _Unit("litro", "litros"),
    "h": _Unit("hora", "horas", feminine=True),
    "min": _Unit("minuto", "minutos"),
    "km": _Unit("kilómetro", "kilómetros"),
    "°C": _Unit("grado Celsius", "grados Celsius"),
}
_PESOS: Final = _Unit("peso", "pesos")
_ROUTES: Final = {
    "VO": "por vía oral",
    "IM": "por vía intramuscular",
    "IV": "por vía intravenosa",
}
# When in doubt the whole expression stays as written, so a rendering never changes a meaning: a
# signed number, a range, a ratio, a fraction, a product, a number grouped by a space, and a
# currency code are all left alone. Only escapes are used for the marks that look alike
# (hyphen, en dash, minus sign, multiplication sign, no-break space), so the source holds none.
_DIGITS: Final = r"\d{1,3}(?:\.\d{3})+|\d+"
# A whole number as written: thousands with a point («12.345») or plain digits.
_NUMBER: Final = rf"(?P<n>{_DIGITS})"
_WHOLE: Final = re.compile(_DIGITS)
_DASHES: Final = r"\-\N{EN DASH}\N{MINUS SIGN}"
_TIMES: Final = r"\xd7"
_OPERATORS: Final = rf"{_DASHES}/{_TIMES}"
_SPACE: Final = r"[ \xa0]"
_GAP: Final = rf"{_SPACE}?"
# A number is read only where nothing makes it part of something else: not the tail of a longer
# figure («2,5 mg», «12:30 h»), not after a sign («-18 °C»), an operator («8-10 h», «1/2 g»,
# «2 x 500 mg», a times sign), nor after a digit and a space («20 000 g»).
_LEFT: Final = (
    rf"(?<![\w.,:{_DASHES}+/{_TIMES}])"
    rf"(?<![{_OPERATORS}]{_SPACE})"
    rf"(?<!\d{_SPACE})"
    rf"(?<!\d{_SPACE}[x{_TIMES}]{_SPACE})"
)
_NOT_BEFORE_DIGIT: Final = r"(?![.,]?\d)"
_UNIT_CODES: Final = "mg|kg|km|ml|min|°C|g|h|l"
# «8 y 10 h»: a bare number (or a quantity, or a signed one that is then left whole) joined to a
# quantity by «y», «a» or «o» is spoken with it, never half. A unit followed by «/» («mg/kg»,
# «km/h») or by a dash and a number or «$» («8 h-10 h») is a ratio or a range: it is matched only
# to be left whole, together with the pair it belongs to («500 mg y 1 g/día»).
_QUANTITY: Final = re.compile(
    rf"(?:{_LEFT}(?P<lead>[{_DASHES}+]?\d[\d.,]*)(?:{_GAP}(?P<lead_unit>{_UNIT_CODES}))?"
    rf"(?P<link>{_SPACE}(?:y|a|o){_SPACE})|{_LEFT})"
    rf"{_NUMBER}{_GAP}(?P<unit>{_UNIT_CODES})(?!\w){_NOT_BEFORE_DIGIT}"
    rf"(?:(?=(?P<joined>/|{_GAP}[{_DASHES}]{_GAP}[$\d])))?"
)
_EVERY: Final = re.compile(rf"(?<!\w)c/{_GAP}(?P<n>\d{{1,3}}){_GAP}h(?!\w){_NOT_BEFORE_DIGIT}")
# «$» is a peso only when no letter touches it before and no capital code follows the amount
# («US$ 5», «CLP$5.000», «$5 USD», «$10 UF»), after no sign, and not in a range («$5-$10»).
_CURRENCY: Final = re.compile(
    rf"(?<![A-Za-z{_DASHES}+])\${_GAP}{_NUMBER}{_NOT_BEFORE_DIGIT}"
    rf"(?!{_GAP}[A-Z]{{2,4}}\b)(?!{_GAP}[{_OPERATORS}]{_GAP}[$\d])"
)
_AFTER_A_DOSE: Final = "|".join(
    ("miligramos?", "kilogramos?", "gramos?", "mililitros?", "litros?", "horas?", "minutos?")
)
_ROUTE: Final = re.compile(rf"\b(?P<dose>{_AFTER_A_DOSE}) (?P<route>VO|IM|IV)\b")
_EVERY_ONE: Final = "cada hora"


def _one(stem: str, *, feminine: bool, bare: bool) -> str:
    """«un» / «veintiún» before a noun, «uno» / «veintiuno» with none, «una» / «veintiuna»."""
    if feminine:
        return f"{stem}{_ONE_FEMININE}"
    if bare:
        return f"{stem}{_ONES[1]}"
    return _ONE_MASCULINE if not stem else f"{stem}ún"


def _below_hundred(number: int, *, feminine: bool, bare: bool) -> str:
    if number < _PER_TEN:
        return _one("", feminine=feminine, bare=bare) if number == 1 else _ONES[number]
    if number < _TWENTY:
        return _TEENS[number - _PER_TEN]
    if number < _THIRTY:
        if number == _TWENTY + 1:
            return _one(_TWENTY_ONE_STEM, feminine=feminine, bare=bare)
        return _TWENTIES[number - _TWENTY]
    tens, unit = divmod(number, _PER_TEN)
    if unit == 0:
        return _TENS[tens]
    return f"{_TENS[tens]} y {_below_hundred(unit, feminine=feminine, bare=bare)}"


def _below_thousand(number: int, *, feminine: bool, bare: bool) -> str:
    if number == _PER_HUNDRED:
        return "cien"
    hundreds, rest = divmod(number, _PER_HUNDRED)
    parts: list[str] = []
    if hundreds:
        word = _HUNDREDS[hundreds]
        parts.append(f"{word.removesuffix('os')}as" if feminine and hundreds > 1 else word)
    if rest:
        parts.append(_below_hundred(rest, feminine=feminine, bare=bare))
    return " ".join(parts)


def number_words(number: int, *, feminine: bool = False, bare: bool = False) -> str:
    """The whole *number* in Spanish words, ready to stand before a noun.

    Args:
        number: A whole number from 0 to ``MAX_SPOKEN_NUMBER`` (999 999).
        feminine: Agree with a feminine noun («una hora», «doscientas horas»).
        bare: No noun follows the number (the first of «1 y 2 mg»): a masculine one is then
            «uno», «veintiuno», «treinta y uno». Before «mil» it stays «veintiún».

    Returns:
        «quinientos», «veintiún» (masculine) or «veintiuna» (feminine), «doce mil trescientos
        cuarenta y cinco», «cero».

    Raises:
        ValueError: If *number* is negative or above the limit.
    """
    if not 0 <= number <= MAX_SPOKEN_NUMBER:
        raise ValueError("number outside 0 to 999999")
    if number == 0:
        return _ONES[0]
    thousands, rest = divmod(number, _PER_THOUSAND)
    parts: list[str] = []
    if thousands:
        before_mil = _below_thousand(thousands, feminine=feminine, bare=False)
        parts.append(_THOUSAND if thousands == 1 else f"{before_mil} {_THOUSAND}")
    if rest:
        parts.append(_below_thousand(rest, feminine=feminine, bare=bare))
    return " ".join(parts)


def _amount(digits: str) -> int | None:
    """The whole number written in *digits* (points are thousands), or ``None`` above the limit."""
    number = int(digits.replace(".", ""))
    return number if number <= MAX_SPOKEN_NUMBER else None


def _words(digits: str, unit: _Unit, *, with_noun: bool = True) -> str | None:
    """«{number in words} {unit}» (the number alone without the noun), or ``None`` above the limit."""
    number = _amount(digits)
    if number is None:
        return None
    spoken = number_words(number, feminine=unit.feminine, bare=not with_noun)
    if not with_noun:
        return spoken
    return f"{spoken} {unit.singular if number == 1 else unit.plural}"


def _lead(match: re.Match[str], unit: _Unit) -> str | None:
    """The spoken lead of «8 y 10 h» («ocho»; with its own unit when it has one), or ``None``
    when it is signed or not a whole number: the expression is then left whole."""
    lead = match.group("lead")
    if not _WHOLE.fullmatch(lead):
        return None
    if code := match.group("lead_unit"):
        return _words(lead, _UNITS[code])
    return _words(lead, unit, with_noun=False)


def _quantity(match: re.Match[str]) -> str:
    if match.group("joined"):
        return match.group(0)
    unit = _UNITS[match.group("unit")]
    spoken = _words(match.group("n"), unit)
    if match.group("lead") is None:
        return match.group(0) if spoken is None else spoken
    lead = _lead(match, unit)
    if spoken is None or lead is None:
        return match.group(0)
    return f"{lead}{match.group('link')}{spoken}"


def _every(match: re.Match[str]) -> str:
    number = _amount(match.group("n"))
    if number is None:
        return match.group(0)
    if number == 1:
        return _EVERY_ONE
    return f"cada {number_words(number, feminine=True)} horas"


def _currency(match: re.Match[str]) -> str:
    return _words(match.group("n"), _PESOS) or match.group(0)


def _route(match: re.Match[str]) -> str:
    return f"{match.group('dose')} {_ROUTES[match.group('route')]}"


def render_spoken(text: str) -> str:
    """*text* with its units and abbreviations in words, for the voice only.

    Args:
        text: A reply as written (and as stored and quoted).

    Returns:
        The string to synthesize: «500 mg» as «quinientos miligramos», «c/8 h» as «cada ocho
        horas», «$12.345» as «doce mil trescientos cuarenta y cinco pesos», «VO», «IM» and «IV»
        after a dose as «por vía oral», «por vía intramuscular» and «por vía intravenosa». What
        the closed dictionary does not name (a decimal, a larger number, another unit) is
        returned unchanged, so the result equals *text* when nothing applies.
    """
    spoken = _EVERY.sub(_every, text)
    spoken = _CURRENCY.sub(_currency, spoken)
    spoken = _QUANTITY.sub(_quantity, spoken)
    return _ROUTE.sub(_route, spoken)
