"""The document secret detector (Plan 0088 D-15, ADR 0029 decision 5): codes never enter a document.

``secret_values`` is a grammar of spoken turns; a document is written text, so it gets its own
deterministic guard, pure and with known limits (it is no promise that no code can be read). The
shapes are closed (Plan 0092 Task 12, ADR 0043 decision 3), so ordinary Spanish is not caught. It
flags:

- «contraseña», «password» or «puk», or «clave» as a noun in a secret shape («la / mi / tu / su
  clave», «clave es», «clave de(l) wifi / acceso / …», and «clave» with a separator within the
  next eight words: «clave:», «clave Netflix:», «clave de mi cuenta de Netflix:»; never «es
  clave», «punto clave», «palabra clave»), followed, within eight words (a separator, «:» «=»
  an arrow, a dash, or a spaced «-» «->» «=>» «|», not counted), by a value: a token of four or
  more characters holding a digit, or any
  token of four or more characters after a separator; or a value right before «es mi clave»
  (the reversed order);
- «pin» followed by a value of digits only («pin GPIO17» is a pin of a board), and «token»
  followed by a value only after «:» or «=» («el token de sesión expira cada 3600 segundos»);
- «código de acceso / de seguridad / secreto» with a value, and a plain «código» with four or
  more digits in a row, unless a qualifier follows («Código Civil», «Código Sanitario», «del
  Trabajo», «postal», «de error», «de producto», «de barras») or «artículo» comes first (a
  qualifier exempts a number only: «código de producto: Zorro4821» is flagged);
- the shape of a card number (13 to 19 digits) that passes the Luhn check, written in groups or
  with a card word («tarjeta», «visa»…) right before it, and an IBAN: an ISO country code, 15 to
  34 characters and the mod-97 check.

A lone run of digits is not flagged: on a real medical text (Plan 0088 B10) record and episode
numbers made 89 of 128 sections «secret», so a code needs its secret word.

The reach is local: a value is looked for eight words after a secret word and three before it, an
IBAN or a card is its own few dozen characters. A manual's «pin 3 del conector», «código de
error E-21», «código de producto ABC123», «E21», a year, «1000 vueltas», a service phone or a
record number pass. A code with no secret word near it is not caught: a known limit of a
deterministic guard.

Known limits of the closed shapes (each pinned as a decision of ADR 0043, not a bug): «Clave
Zorro4821» with no label and no article; «Nota clave: X» and «Dato clave: X» (the idiom «punto
clave» must pass); «pin: 12a4» (a pin is all digits); «Token abcd1234» without a separator; a
lowercase IBAN; a 3-digit security code or CVV. Fail-closed false positives kept on purpose (a
dropped section is safe, a code let through is not): «Pregunta clave del examen: 1200 puntos»,
«Una pieza clave del motor - modelo WM12», and an article-led «la clave» with a digit within eight
words («La clave del éxito es la constancia, no 2024.»).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from server.secret_values import SECRET_WORDS
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

__all__ = ["PIECE_JOINS", "flags_secret", "flags_secret_joined"]

#: The two joins a code (or an order) can hide behind when texts are read one after the other: a
#: space, the glue the cutter packs words with, and a line break, how pages and paragraphs follow.
PIECE_JOINS: Final = (" ", "\n")

_CLAVE_WORDS: Final = frozenset({"clave", "claves"})
_PIN_WORDS: Final = frozenset({"pin"})
_TOKEN_WORDS: Final = frozenset({"token"})
_CODE_WORDS: Final = frozenset({"codigo", "codigos"})
# The spoken guard's words with no other meaning in Spanish (one definition, `secret_values`) and
# the written ones; «clave», «pin», «token» and «código» have a shape of their own below.
_SECRET_WORDS: Final = (SECRET_WORDS - _CODE_WORDS - _CLAVE_WORDS - _PIN_WORDS) | {
    "password",
    "puk",
}
# «código» is a secret word only in these shapes; otherwise it is an error or a product code.
_SECRET_CODE_NEXT: Final = (("de", "acceso"), ("de", "seguridad"), ("secreto",))
# A qualifier that makes the digits after «código» a number of the thing it names, not a code.
_CODE_QUALIFIERS: Final = (
    ("civil",),
    ("sanitario",),
    ("postal",),
    ("del", "trabajo"),
    ("de", "error"),
    ("de", "producto"),
    ("de", "barras"),
)
_ARTICLE_WORD: Final = "articulo"
# «clave» is a noun in a secret shape after one of these («la clave», «mis claves»)...
_CLAVE_ARTICLES: Final = frozenset({"la", "las", "mi", "mis", "tu", "tus", "su", "sus"})
# ...never after these («es clave», «punto clave», «palabra clave»), whatever follows it...
_NOT_SECRET_BEFORE_CLAVE: Final = frozenset(
    {
        "es",
        "son",
        "fue",
        "era",
        "sera",
        "muy",
        "punto",
        "palabra",
        "factor",
        "paso",
        "tecla",
        "idea",
        "tema",
        "nota",
        "dato",
        "elemento",
        "aspecto",
    }
)
# ...and otherwise when it is followed by a separator, a copula, or what it opens.
_COPULAS: Final = frozenset({"es", "son"})
_OF_WORDS: Final = frozenset({"de", "del"})
_OPENS_WORDS: Final = _OF_WORDS | {"la", "el"}
_OPENED: Final = frozenset(
    {
        "wifi",
        "acceso",
        "seguridad",
        "router",
        "red",
        "caja",
        "cuenta",
        "correo",
        "email",
        "banco",
        "usuario",
        "porton",
        "puerta",
        "alarma",
        "telefono",
        "celular",
        "movil",
        "computador",
        "internet",
        "tarjeta",
        "cajero",
        "app",
    }
)
_CARD_WORDS: Final = frozenset(
    {"tarjeta", "visa", "mastercard", "amex", "credito", "debito", "redcompra"}
)
_CARD_LOOKBEHIND: Final = 4
# «:» and «=», an arrow («→») and the en and em dashes, which a note uses as a label's colon.
_SEPARATOR_CHARS: Final = ":=→–—"  # noqa: RUF001 - the en dash is meant
# Also these as whole tokens, spaced out («Clave Netflix - Zorro4821», «-> », «=>», «|»): the same
# marks inside a word or a number («E-21», «1000-2000», «220-V») are no separator.
_SEPARATOR_TOKENS: Final = ("=>", "->", "-", "|")
_SEPARATORS: Final = frozenset(_SEPARATOR_CHARS) | set(_SEPARATOR_TOKENS)
# A word ending in one of these closes its sentence: the next word is no neighbour of it.
_SENTENCE_MARKS: Final = (".", "!", "?", "…")
_LOOKAHEAD: Final = 8
# «1234 es mi clave»: a value and a copula or article in the three words before the secret word.
_LOOKBEHIND: Final = 3
_VALUE_AND_COPULA: Final = 2
_COPULA_WORDS: Final = frozenset({"es", "mi", "la", "tu", "su"})
_SEPARATOR_AND_VALUE: Final = 2
_MIN_VALUE: Final = 4
_CODE_DIGITS: Final = re.compile(r"\d{4,}")
# A word, or one separator («=>» is tried before «=»; a spaced «-», «->» or «|» is a whole word).
_TOKEN: Final = re.compile(rf"=>|[{_SEPARATOR_CHARS}]|[^\s{_SEPARATOR_CHARS}]+")
_CARD: Final = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")
_IBAN: Final = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
# The ISO country codes that issue IBANs (the SWIFT registry): «WM» of a model name is none.
_IBAN_COUNTRIES: Final = frozenset(
    re.findall(
        r"[A-Z]{2}",
        "AD AE AL AT AZ BA BE BG BH BR BY CH CR CY CZ DE DK DO EE EG ES FI FO FR GB GE GI GL GR GT "
        "HR HU IE IL IQ IS IT JO KW KZ LB LC LI LT LU LV LY MC MD ME MK MR MT MU NL NO PK PL PS PT "
        "QA RO RS SA SC SD SE SI SK SM ST SV TL TN TR UA VA VG XK",
    )
)
_IBAN_LENGTHS: Final = range(15, 35)
_IBAN_HEAD: Final = 4
_IBAN_MODULUS: Final = 97
_ALPHANUMERIC_BASE: Final = 36
_CARD_MIN: Final = 13
_LUHN_BASE: Final = 10
_LUHN_DOUBLE_OVER: Final = 9

#: Whether a token is a value, given whether a «:» or «=» came before it.
type _ValueTest = Callable[[str, bool], bool]


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value *= 2
            if value > _LUHN_DOUBLE_OVER:
                value -= _LUHN_DOUBLE_OVER
        total += value
    return total % _LUHN_BASE == 0


def _tokens(text: str) -> tuple[list[str], frozenset[int]]:
    """The tokens of *text*, each folded into one word («E-21» is «e21»), separators kept, and
    the indexes of the tokens the word before does not qualify: it ends a sentence («.», «!», «?»,
    «…»), or it is the only word of the line above, list and heading marks aside («Nota\\nClave:
    …», «## Nota», «- Dato», «1. Dato»). Only a line of two words or more that runs on into the
    next («un factor\\nclave: …») is a wrap, not a break: when in doubt the word exempts nothing."""
    tokens: list[str] = []
    breaks: set[int] = set()
    words_on_line = 0
    previous_end = 0
    previous_raw = ""
    for match in _TOKEN.finditer(text):
        raw = match.group()
        new_line = bool(tokens) and "\n" in text[previous_end : match.start()]
        if tokens and (previous_raw.endswith(_SENTENCE_MARKS) or (new_line and words_on_line <= 1)):
            breaks.add(len(tokens))
        if new_line:
            words_on_line = 0
        if any(character.isalpha() for character in raw):
            words_on_line += 1
        tokens.append(raw if raw in _SEPARATORS else normalize_spanish(raw).replace(" ", ""))
        previous_end, previous_raw = match.end(), raw
    return tokens, frozenset(breaks)


def _folded(text: str) -> list[str]:
    """The tokens of *text*, each folded into one word («E-21» is «e21»); separators kept."""
    return _tokens(text)[0]


def _any_value(token: str, labelled: bool) -> bool:
    """Four or more characters holding a digit, or any four after «:» or «=»."""
    return len(token) >= _MIN_VALUE and (labelled or any(char.isdigit() for char in token))


def _digit_value(token: str, labelled: bool) -> bool:  # noqa: ARG001 - a `_ValueTest`
    """Four or more digits and nothing else (a pin)."""
    return len(token) >= _MIN_VALUE and token.isdigit()


def _labelled_value(token: str, labelled: bool) -> bool:
    """Four or more characters, only after «:» or «=» (a token)."""
    return labelled and len(token) >= _MIN_VALUE


def _value_after(tokens: list[str], start: int, is_value: _ValueTest) -> bool:
    """Whether a value follows the secret word at *start* within ``_LOOKAHEAD`` words."""
    labelled, seen = False, 0
    for token in tokens[start + 1 :]:
        if token in _SEPARATORS:
            labelled = True
            continue
        if is_value(token, labelled):
            return True
        seen += 1
        if seen == _LOOKAHEAD:
            break
    return False


def _value_before(tokens: list[str], index: int, is_value: _ValueTest) -> bool:
    """«1234 es mi clave»: a value right before «es» and the secret word (or its article)."""
    before = [t for t in tokens[max(0, index - _LOOKBEHIND) : index] if t not in _SEPARATORS]
    return (
        len(before) >= _VALUE_AND_COPULA
        and before[-1] in _COPULA_WORDS
        and any(is_value(t, False) for t in before[:-1])
    )


def _starts_with(tokens: list[str], shapes: tuple[tuple[str, ...], ...]) -> bool:
    return any(tokens[: len(shape)] == list(shape) for shape in shapes)


def _is_secret_code(tokens: list[str], index: int) -> bool:
    return _starts_with(tokens[index + 1 : index + 3], _SECRET_CODE_NEXT)


def _opens_a_secret(ahead: list[str]) -> bool:
    """«clave wifi», «clave de la caja», and any «clave del portal:» / «clave del portal es»."""
    following = ahead[:4]
    opened = [word for word in following if word not in _OPENS_WORDS]  # «de la caja» is «caja»
    if not opened:
        return False
    return opened[0] in _OPENED or (
        following[0] in _OF_WORDS
        and len(opened) > 1
        and (opened[1] in _SEPARATORS or opened[1] in _COPULAS)
    )


def _is_clave_noun(tokens: list[str], index: int, breaks: frozenset[int]) -> bool:
    """Whether «clave» at *index* is the noun of a secret («la clave», «clave:», «clave wifi»).

    An article before it makes it the noun even across a line break («mi\\nclave 4821» is a wrapped
    sentence). The exemption only counts a word on its own line and in its own sentence: a «Nota»
    above, or the end of the sentence before, exempts nothing. The opened shape («clave del wifi»,
    «clave de acceso») is a secret's name whatever word precedes it.
    """
    previous = tokens[index - 1] if index else ""
    if previous in _CLAVE_ARTICLES:
        return True
    ahead = tokens[index + 1 : index + 1 + _LOOKAHEAD]
    if _opens_a_secret(ahead):
        return True
    before = previous if index not in breaks else ""
    if before in _NOT_SECRET_BEFORE_CLAVE:
        return False
    if ahead[:1] and ahead[0] in _COPULAS:
        return True
    # «clave:», and «clave Netflix -» / «clave de mi cuenta de Netflix:» with a label before the
    # separator (the value lookahead's own reach: a longer label has no value in reach anyway).
    return any(token in _SEPARATORS for token in ahead)


def _labelled_code(after_qualifier: list[str]) -> bool:
    """«: Zorro4821» right after a qualifier: four or more characters, a digit, not all digits."""
    if len(after_qualifier) < _SEPARATOR_AND_VALUE or after_qualifier[0] not in _SEPARATORS:
        return False
    value = after_qualifier[1]
    return _any_value(value, labelled=False) and not value.isdigit()


def _code_with_digits(tokens: list[str], index: int) -> bool:
    """A plain «código» followed by four digits in a row, with no qualifier or «artículo»."""
    following = tokens[index + 1 : index + 1 + _LOOKAHEAD]
    for qualifier in _CODE_QUALIFIERS:
        if _starts_with(following, (qualifier,)):
            # The exemption is for a number («código de error 4021»), not for «código de
            # producto: Zorro4821»: a labelled value that is no plain number is a code.
            return _labelled_code(following[len(qualifier) :])
    for token in following:
        if token == _ARTICLE_WORD:
            return False
        if _CODE_DIGITS.search(token):
            return True
    return False


def _word_flags(tokens: list[str], index: int, breaks: frozenset[int]) -> bool:
    """Whether the word at *index* is a secret word with its value, in one of its shapes."""
    word = tokens[index]
    if word in _CODE_WORDS:
        if _is_secret_code(tokens, index):
            return _value_after(tokens, index, _any_value) or _value_before(
                tokens, index, _any_value
            )
        return _code_with_digits(tokens, index)
    if word in _CLAVE_WORDS:
        return _is_clave_noun(tokens, index, breaks) and (
            _value_after(tokens, index, _any_value) or _value_before(tokens, index, _any_value)
        )
    if word in _PIN_WORDS:
        return _value_after(tokens, index, _digit_value) or _value_before(
            tokens, index, _digit_value
        )
    if word in _TOKEN_WORDS:
        return _value_after(tokens, index, _labelled_value)
    return word in _SECRET_WORDS and (
        _value_after(tokens, index, _any_value) or _value_before(tokens, index, _any_value)
    )


def _secret_word_with_value(text: str) -> bool:
    tokens, breaks = _tokens(text)
    return any(_word_flags(tokens, index, breaks) for index in range(len(tokens)))


def _card_number(text: str) -> bool:
    """A Luhn-valid 13-19 digit run, grouped («4111 1111 …») or after a card word."""
    for match in _CARD.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) < _CARD_MIN or not _luhn(digits):
            continue
        before = _folded(text[: match.start()])[-_CARD_LOOKBEHIND:]
        if digits != match.group() or _CARD_WORDS & set(before):
            return True
    return False


def _iban_check(compact: str) -> bool:
    """An ISO country, a length of 15 to 34 and the mod-97 check of the IBAN standard."""
    if compact[:2] not in _IBAN_COUNTRIES or len(compact) not in _IBAN_LENGTHS:
        return False
    rearranged = compact[_IBAN_HEAD:] + compact[:_IBAN_HEAD]
    number = int("".join(str(int(char, _ALPHANUMERIC_BASE)) for char in rearranged))
    return number % _IBAN_MODULUS == 1


def _iban(text: str) -> bool:
    """An IBAN, whole or followed by capital words (each group end is tried as its end)."""
    for match in _IBAN.finditer(text):
        compact = ""
        for group in match.group().split(" "):
            compact += group
            if _iban_check(compact):
                return True
    return False


def flags_secret(text: str) -> bool:
    """Whether *text* holds a code, a key or an account number in one of the closed shapes.

    Args:
        text: A document's text, a section, a camera reading or a reply.

    Returns:
        ``True`` when any shape matches; the text is never logged.
    """
    return _secret_word_with_value(text) or _card_number(text) or _iban(text)


def flags_secret_joined(pieces: Sequence[str]) -> bool:
    """Whether *pieces* read together, as one text, hold a code, a key or an account number.

    The pieces are joined by a space, the glue the cutter packs words with (an IBAN's groups are
    separated by spaces), and by a line break, how pages and paragraphs follow each other: a
    secret that shows only across two pieces is flagged, whichever join shows it.

    Args:
        pieces: Texts that will be read or spoken one after the other (sections, sentences,
            pages).

    Returns:
        ``True`` when either join is flagged; the text is never logged.
    """
    return any(flags_secret(glue.join(pieces)) for glue in PIECE_JOINS)
