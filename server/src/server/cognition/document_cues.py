"""The document cue: a closed grammar, no model (Plan 0088 D-11, ADR 0034 decision 3).

A **strong** cue says the owner's possession: «según {colección} …» and «busca en {colección} …»,
where the collection is «mis documentos», «mis papeles», «mi documento» or «mi documentación»;
also «¿qué dice mi {tipo} de {nombre} sobre …?» and «en mi {tipo} de {nombre}, …». «mi papel»
(singular) is no collection: it also means «my role». A **weak** one does not say possession:
«¿qué dice el/la {tipo} de {nombre} sobre …?», «en el/la {tipo} de {nombre}, ¿…?». ``{tipo}`` is
a closed list. The cue's ``named`` words find the document by its title; ``query`` is what to
look for inside it. A closed outline question («¿qué temas trae el {tipo} de {nombre}?», «¿de qué
trata …?», «¿qué contiene …?») has no query: its cue sets ``outline`` and asks for the document's
outline (Plan 0092). Over every document (ADR 0044 decision 4), «¿qué dicen mis documentos sobre
…?» and «¿tengo algún documento sobre …?» are strong; «¿tengo algo sobre …?» and «¿qué me recetaron
para …?» are weak. ``uncued_cue`` is apart: any other question, asked with no cue, which the
controller consults last and strictly (ADR 0044 decision 1). Pure: no I/O.
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
import re
from typing import Final
import unicodedata

from server.cognition.definition_cues import defined_term
from server.cognition.document_types import DOCUMENT_TYPES
from server.cognition.household_request import (
    has_question_mark,
    states_a_request,
    without_leading_fillers,
)
from server.cognition.recall_cues import CueStrength, content_words, specific_words
from server.cognition.spoken_dates import day_month_label
from server.text_keys import normalize_spanish

__all__ = [
    "COUNT_ONLY_FRAMING_WORDS",
    "DOCUMENT_TYPES",
    "FRAMING_WORDS",
    "NUMBER_WORDS",
    "DocumentCue",
    "NamedDate",
    "PaperAsk",
    "asks_a_question",
    "classify_document_cue",
    "classify_paper_question",
    "is_keep_phrase",
    "is_reading_request",
    "number_tokens",
    "uncued_cue",
]

_TYPES: Final = "|".join(DOCUMENT_TYPES)
#: Words of a question that only frame it, folded: they say nothing about what it asks. The
#: answer's scoring and the search's word-hit count both leave them out.
FRAMING_WORDS: Final = frozenset(
    {"dice", "dicen", "segun", "documento", "documentos", "documentacion", "papeles"}
)
#: Left out of the word-hit count alone (Plan 0094, F-5), since the answer scores with them:
#: asking and command words, the other forms of «decir», and the English function words.
COUNT_ONLY_FRAMING_WORDS: Final = frozenset(
    {
        "cuanto", "cuanta", "cuantos", "cuantas", "busca", "buscar", "buscame", "dura", "duran",
        "dime", "diga", "digan", "dijo", "dijeron", "decia", "decian", "decir",
        "tengo", "tiene", "tienes", "hay", "debo", "necesito", "quiero", "saber", "significa",
        "cuesta", "vence", "esta",
        "the", "of", "an", "in", "on", "to", "is", "and",
    }
)  # fmt: skip
# What a question about nothing in particular is made of («¿cómo estás?», «¿quién eres?», «¿qué
# puedes hacer?»), folded: with nothing else said there is nothing to look for in a document.
_SMALL_TALK_WORDS: Final = frozenset(
    {
        "estas", "estan", "estoy", "eres", "soy", "tal", "ti", "hoy", "ahora",
        "puedes", "puedo", "sabes", "haces", "hacer", "hago", "dices",
    }
)  # fmt: skip
# The asking words as Whisper writes them in a question it left with no mark (about 3 in 10).
_ACCENTED_ASKING: Final = re.compile(
    r"\b(?:qué|cuál(?:es)?|quién(?:es)?|cuándo|cuánt[oa]s?|cómo|dónde)\b"
)
_ASKING_AFTER_A_LINK: Final = re.compile(
    r"(?:para|en|de|con|cada|desde|hasta) (?:que|cual|quien|cuando|cuant[oa]s?|donde)\b"
)
_COLLECTION: Final = r"(?:mis? (?:documentos?|documentacion)|mis papeles)"
_ALL_SOURCES: Final = (
    re.compile(rf"(?:^| )segun {_COLLECTION} (?P<query>.+)$"),
    re.compile(rf"(?:^| )busca(?:me)? en {_COLLECTION} (?P<query>.+)$"),
)
# The other closed ways of asking all of them (ADR 0044 decision 4). «Tengo …» and «qué me recetaron
# …» open the question: inside a sentence («no sé si tengo algún papel …») they tell something.
_OPENING: Final = r"^(?:(?:iroko|oye|a ver|por favor) )*"
_ON: Final = r"(?:sobre|acerca del|acerca de|del|de)"
_ASKED_OF_ALL: Final = (
    (
        CueStrength.STRONG,
        re.compile(
            r"(?:^| )que (?:dicen (?:mis documentos|mis papeles)|dice mi documentacion)"
            rf" {_ON} (?P<query>.+)$"
        ),
    ),
    (
        CueStrength.STRONG,
        re.compile(rf"{_OPENING}tengo algun (?:documento|papel) {_ON} (?P<query>.+)$"),
    ),
    (
        CueStrength.WEAK,
        re.compile(rf"{_OPENING}tengo algo (?:sobre|acerca del|acerca de) (?P<query>.+)$"),
    ),
)
# The query is the whole question as it was said, accents and all: a prescription seldom holds
# «recetaron», so its meaning must find it, and «recetaron presion» and the folded question were both
# too far from it (Plan 0096 Task 4, with granite-embedding:278m).
_PRESCRIBED: Final = re.compile(
    rf"{_OPENING}que me (?:recetaron|receto)(?: (?:el|la) (?:medic[oa]|doctora?))?"
    r" para (?P<about>.+)$"
)
_PRESCRIBED_AS_SAID: Final = re.compile(r"(?i)\bqu[eé] me recet[^?.!]+")
_WHAT_IT_SAYS: Final = re.compile(
    rf"(?:^| )que dice (?P<det>mi|el|la) (?P<type>{_TYPES}) (?:de|del) (?P<rest>.+)$"
)
_INSIDE: Final = re.compile(rf"^en (?P<det>mi|el|la) (?P<type>{_TYPES}) (?:de|del) (?P<rest>.+)$")
# «qué dice el informe canario 2 sobre …»: no «de» after the type, so only «sobre» or «acerca de»
# closes the name (Plan 0093 Task 11).
_WHAT_IT_SAYS_NAMED: Final = re.compile(
    rf"(?:^| )que dice (?P<det>mi|el|la) (?P<type>{_TYPES}) (?P<name>.+?)"
    r" (?:sobre|acerca del|acerca de) (?P<query>.+)$"
)
_ABOUT: Final = re.compile(r" (?:sobre|acerca del|acerca de) ")
_OF: Final = re.compile(r" (?:de|del) ")
# The words that open the question inside «en el manual de X, ¿cuánto dura…?» without a comma.
_ASKING: Final = re.compile(
    r" (?:que|cual|cuales|cuanto|cuanta|cuantos|cuantas|como|cuando|donde) "
)


# The closed outline questions (Plan 0092 Task 14, ADR 0043 decision 5): «¿qué temas trae el manual
# de la lavadora?», «¿de qué trata …?», «¿qué contiene …?». The name ends the question: a name
# that goes on with a question word or a preposition («sobre el filtro», «para …», «cuando …») is a
# question about a sentence of the document, not about its outline.
_OUTLINE: Final = re.compile(
    r"^(?:(?:iroko|oye|a ver|por favor) )*"
    r"(?:que temas (?:trae|tiene)|de que trata|que contiene) "
    rf"(?P<det>mi|el|la) (?P<type>{_TYPES}) (?P<of>(?:de|del) )?(?P<name>.+?)"
    r"(?: (?:iroko|por favor))*$"
)
_NOT_A_NAME: Final = re.compile(
    r" (?:sobre|acerca|para|que|cual|cuales|cuanto|cuanta|cuantos|cuantas|como|cuando|donde"
    r"|con|en|si|por) "
)


#: The numbers a question says as words (Whisper writes both), «uno» first.
NUMBER_WORDS: Final = (
    "uno",
    "dos",
    "tres",
    "cuatro",
    "cinco",
    "seis",
    "siete",
    "ocho",
    "nueve",
    "diez",
)
# The month names, folded, from the one spoken-date reader (no third list of them).
_MONTH_NAMES: Final = tuple(
    day_month_label(date(2001, month, 1)).rsplit(" ", 1)[-1] for month in range(1, 13)
)
_TRAILING_DATE: Final = re.compile(
    r"(?:^| )(?:(?:del|de|el) )?(?P<day>primero|\d{1,2})(?: ?[º°])? de (?P<month>"
    + "|".join(_MONTH_NAMES)
    + r")(?: (?:de|del) (?P<year>\d{4}))?$"
)
# «3/3/2026» and «03-03-2026», folded: the day, the month and the year apart.
_NUMERIC_DATE: Final = re.compile(
    r"(?:^| )(?:(?:del|de|el) )?(?P<day>\d{1,2}) (?P<month>\d{1,2}) (?P<year>\d{4})$"
)
_TRAILING_NUMBER: Final = re.compile(
    r"(?:^| )(?:numero )?(?P<number>\d+|" + "|".join(NUMBER_WORDS) + ")$"
)
_BASE_YEAR: Final = 2000  # a leap year: «29 de febrero» without a year is a date


def number_tokens(number: int) -> frozenset[str]:
    """The folded tokens that say *number* in a title or a question: its digits, its word."""
    words = {NUMBER_WORDS[number - 1]} if 1 <= number <= len(NUMBER_WORDS) else set()
    return frozenset({str(number), *words})


@dataclass(frozen=True)
class NamedDate:
    """A document date as it is said, often with no year («el del 3 de marzo»).

    Not a ``datetime.date``: the spoken date has no year unless the owner says one.
    """

    day: int
    month: int
    year: int | None = None

    def picks(self, document_date: date | None, title: str) -> bool:
        """Whether a document with this stored date (or, with none, this title) is the one said.

        Args:
            document_date: The stored day the document is about, or ``None``.
            title: The document's title; with no stored date it may hold the date said.
        """
        if document_date is not None:
            return (document_date.day, document_date.month) == (self.day, self.month) and (
                self.year is None or document_date.year == self.year
            )
        said = f"{self.day} de {_MONTH_NAMES[self.month - 1]}"
        if self.year is not None:
            said = f"{said} de {self.year}"
        return f" {said} " in f" {normalize_spanish(title)} "


@dataclass(frozen=True)
class DocumentCue:
    """A document question.

    Attributes:
        strength: Strong when the owner's possession is said, else weak.
        named: The content words of «{tipo} {nombre}» (folded); empty for «mis documentos».
        query: What to look for, folded; empty for an outline question. «¿Qué me recetaron para
            …?» keeps its accents.
        specific: The query's specific words (``recall_cues.specific_words``), the named
            document's words left out.
        outline: ``True`` for «¿qué temas trae el {tipo} de {nombre}?»: the answer is the
            document's outline, not a quoted sentence.
        listing: ``True`` for «¿qué documentos tienes?»: the answer is the count and the first
            titles of the owner's documents (Plan 0093 D-26); no name, no query.
        term: The term of a definition question (``definition_cues.defined_term``, read on the
            whole message, as the answer reads it), else ``None``.
        followup: ``True`` for «¿y qué dice el informe sobre …?»: no document is named, so the
            route reads the one of its follow-up slot, or nothing (Plan 0093 D-27).
        newest: ``True`` for «¿cuál fue mi último {tipo}?» (no query: the answer is its title and
            date) and «¿qué dice mi último {tipo} sobre …?»: only the document of the greatest
            date among the titles that hold every ``named`` word, the type included, is read.
        uncued: ``True`` for a question that asked for no document (``uncued_cue``): only
            ``normal`` documents are read, under a stricter distance, and a question that finds
            nothing is ordinary conversation (ADR 0044 decisions 1 to 3).
    """

    strength: CueStrength
    named: tuple[str, ...]
    query: str
    specific: frozenset[str] = frozenset()
    outline: bool = False
    named_number: int | None = None
    named_date: NamedDate | None = None
    picked: frozenset[str] = frozenset()
    listing: bool = False
    followup: bool = False
    term: tuple[str, ...] | None = None
    newest: bool = False
    uncued: bool = False


@dataclass(frozen=True)
class _Name:
    """A name split from its picker: the words that find the title, and the number or date."""

    words: str
    number: int | None = None
    day: NamedDate | None = None
    picked: frozenset[str] = frozenset()


def _named_date(match: re.Match[str]) -> NamedDate | None:
    """The date of a trailing «3 de marzo [de 2026]» or «3/3/2026»; ``None`` if it does not exist."""
    day = 1 if match["day"] == "primero" else int(match["day"])
    said = match["month"]
    month = int(said) if said.isdigit() else _MONTH_NAMES.index(said) + 1
    year = int(match["year"]) if match["year"] else None
    if (
        not 1 <= month <= len(_MONTH_NAMES)
        or not 1 <= day <= monthrange(year or _BASE_YEAR, month)[1]
    ):
        return None
    return NamedDate(day, month, year)


def _split_picker(name: str) -> _Name:
    """The name without a trailing date («del 3 de marzo») or number («2», «número dos»).

    A number said as a word stays among the words (it is a word of the name as much as a number);
    the search then reads it as a picker through ``number_tokens``.
    """
    match = _TRAILING_DATE.search(name) or _NUMERIC_DATE.search(name)
    if match and (day := _named_date(match)):
        return _Name(name[: match.start()].strip(), day=day, picked=frozenset(match[0].split()))
    if match := _TRAILING_NUMBER.search(name):
        number = match["number"]
        value = int(number) if number.isdigit() else NUMBER_WORDS.index(number) + 1
        kept = name[: match.start()] if number.isdigit() else f"{name[: match.start()]} {number}"
        return _Name(kept.strip(), number=value, picked=frozenset(match[0].split()))
    return _Name(name)


def _split_about(rest: str) -> tuple[str, str] | None:
    """``(name, query)`` of «{nombre} sobre {query}», else at the last «de»."""
    if match := _ABOUT.search(rest):
        return rest[: match.start()], rest[match.end() :]
    found = list(_OF.finditer(rest))
    if not found:
        return None
    last = found[-1]
    return rest[: last.start()], rest[last.end() :]


def _split_inside(message: str, rest: str) -> tuple[str, str] | None:
    """``(name, query)`` of «en el {tipo} de {nombre}, ¿query?»: at the comma, else the asking word."""
    if "," in message:
        after = normalize_spanish(message.split(",", 1)[1])
        name = rest.removesuffix(after).strip()
        return (name, after) if after and name else None
    if match := _ASKING.search(rest):
        return rest[: match.start()], rest[match.start() + 1 :]
    return None


def _cue(
    message: str, strength: CueStrength, kind: str, name: str, query: str
) -> DocumentCue | None:
    if not query.strip() or not content_words(query):
        return None
    split = _split_picker(name)
    named_words = content_words(f"{kind} {split.words}")
    excluded = set(named_words) | set(f"{kind} {name}".split())
    return DocumentCue(
        strength=strength,
        named=named_words,
        query=query.strip(),
        specific=frozenset(specific_words(message) - excluded),
        named_number=split.number,
        named_date=split.day,
        picked=split.picked,
        term=defined_term(message),
    )


def _says(text: str) -> tuple[str, str, str, str] | None:
    """``(det, type, name, query)`` of «qué dice el {tipo} [de] {nombre} sobre …», or ``None``."""
    if match := _WHAT_IT_SAYS.search(text):
        parts = _split_about(match["rest"])
        return None if parts is None else (match["det"], match["type"], *parts)
    match = _WHAT_IT_SAYS_NAMED.search(text)
    # «mi carta que llegó ayer sobre …» tells of a letter, it names none.
    if match and not _NOT_A_NAME.search(f" {match['name']} "):
        return match["det"], match["type"], match["name"], match["query"]
    return None


def _framed(message: str, query: str) -> DocumentCue | None:
    """The cue of «el {tipo} de {nombre} sobre …» asked inside «según mis documentos», or None.

    The framing says the owner's possession, so the cue is strong; the type and the name find
    the document by its title (ADR 0043 decision 5). A name with no listed type («el audio de
    WhatsApp») names nothing here: the search matches its specific words with the titles.
    """
    if (says := _says(query)) is None or not content_words(says[2]):
        return None
    return _cue(message, CueStrength.STRONG, says[1], says[2], says[3])


def _outline_cue(normalized: str) -> DocumentCue | None:
    """The cue of an outline question («¿qué temas trae el manual de la lavadora?»), or None."""
    if not (match := _OUTLINE.match(normalized)):
        return None
    name = match.group("name")
    if _NOT_A_NAME.search(f" {name} ") or not content_words(name):
        return None
    if match["of"] is None and not (_split_picker(name).number or _split_picker(name).day):
        return None  # no «de» after the type: only «el informe canario 2» or «… del 3 de marzo»
    strength = CueStrength.STRONG if match.group("det") == "mi" else CueStrength.WEAK
    split = _split_picker(name)
    return DocumentCue(
        strength=strength,
        named=content_words(f"{match.group('type')} {split.words}"),
        query="",
        outline=True,
        named_number=split.number,
        named_date=split.day,
        picked=split.picked,
    )


# «¿Qué documentos tienes?» (Plan 0093 D-26): the whole message, with the usual fillers around it
# and an optional «míos» / «guardados» / «de mí» on either side of the verb.
_LISTING_OWN: Final = r"(?: (?:mios|guardados|de mi))*"
_LISTING: Final = re.compile(
    r"^(?:(?:iroko|oye|a ver|por favor) )*"
    rf"(?:dime )?(?:que|cuantos) (?:documentos|papeles){_LISTING_OWN} (?:tienes|tengo){_LISTING_OWN}"
    r"(?: (?:iroko|por favor))*$"
)


def _listing_cue(normalized: str) -> DocumentCue | None:
    """The cue of «¿qué documentos tienes?», or None."""
    if not _LISTING.match(normalized):
        return None
    return DocumentCue(strength=CueStrength.STRONG, named=(), query="", listing=True)


# The follow-up forms (Plan 0093 D-27), the whole message, the leading «y» required: «¿y qué dice
# el informe sobre …?», «¿y qué dice ahí / eso sobre …?», «¿y qué más dice sobre …?».
_FOLLOWUP: Final = re.compile(
    r"^(?:(?:iroko|oye|a ver|por favor) )*y "
    rf"(?:que dice (?:(?:el|la) (?:{_TYPES})|ahi|eso)|que mas dice) "
    r"(?:sobre|acerca del|acerca de) (?P<query>.+?)(?: (?:iroko|por favor))*$"
)


def _followup_cue(normalized: str, message: str) -> DocumentCue | None:
    """The cue of a follow-up question that names no document, or None."""
    match = _FOLLOWUP.match(normalized)
    if match is None or not content_words(match["query"]):
        return None
    return DocumentCue(
        strength=CueStrength.WEAK,
        named=(),
        query=match["query"],
        specific=specific_words(message),
        followup=True,
    )


# «¿Cuál (cuándo) fue mi último examen [de sangre]?» and «¿qué dice mi último examen sobre …?» (ADR
# 0044 decision 4): the kind is a listed type, and the first form ends with its name.
_LAST_OF: Final = rf"mi ultim[oa] (?P<type>{_TYPES})(?: (?:de|del) (?P<name>.+?))?"
_WHICH_IS_NEWEST: Final = re.compile(
    rf"{_OPENING}(?:cual|cuando) (?:fue|es) {_LAST_OF}(?: (?:iroko|por favor))*$"
)
_NEWEST_SAYS: Final = re.compile(
    rf"(?:^| )que dice {_LAST_OF} (?:sobre|acerca del|acerca de) (?P<query>.+)$"
)
# They say no kind of document: the newest of all is asked for, and no title has to hold them.
_ANY_KIND: Final = frozenset({"documento", "papel"})


def _newest_cue(normalized: str, message: str) -> DocumentCue | None:
    """The strong cue of a question about the newest document of a kind, or ``None``."""
    match = _WHICH_IS_NEWEST.match(normalized) or _NEWEST_SAYS.search(normalized)
    if match is None:
        return None
    name = match["name"] or ""
    if name and (_NOT_A_NAME.search(f" {name} ") or not content_words(name)):
        return None
    said = content_words(f"{match['type']} {name}")
    named = tuple(word for word in said if word not in _ANY_KIND)
    if (query := match.groupdict().get("query")) is None:
        return DocumentCue(strength=CueStrength.STRONG, named=named, query="", newest=True)
    cue = _cue(message, CueStrength.STRONG, match["type"], name, query)
    return None if cue is None else replace(cue, named=named, newest=True)


def asks_a_question(message: str) -> bool:
    """Whether *message* has an interrogative form: a question mark, or an opening question word.

    Args:
        message: Raw transcript or chat text in Spanish.
    """
    return states_a_request(normalize_spanish(message), marked=has_question_mark(message))


def _all_cue(normalized: str, message: str) -> DocumentCue | None:
    """The cue of a closed question over every document, or ``None``: the collection said first
    («según mis documentos …»), then the other ways of asking (ADR 0044 decision 4)."""
    for pattern in _ALL_SOURCES:
        if match := pattern.search(normalized):
            query = match["query"]
            return _framed(message, query) or _cue(message, CueStrength.STRONG, "", "", query)
    for strength, pattern in _ASKED_OF_ALL:
        if match := pattern.search(normalized):
            return _cue(message, strength, "", "", match["query"])
    if match := _PRESCRIBED.match(normalized):
        said = _PRESCRIBED_AS_SAID.search(unicodedata.normalize("NFC", message))
        if said and content_words(match["about"]):
            return _cue(message, CueStrength.WEAK, "", "", said[0].lower())
    return None


def classify_document_cue(message: str) -> DocumentCue | None:
    """Return the document question *message* asks, or ``None`` when it asks none.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        The cue; ``None`` for no cue, or a cue with nothing to look for. «Según mis documentos,
        ¿qué dice el manual del horno sobre …?» still names its document («manual horno»).
        «¿Qué temas trae el manual de la lavadora?» (and «¿de qué trata …?», «¿qué contiene …?»)
        is the outline cue: ``outline`` is set and there is no query. «¿Qué documentos tienes?»
        (alone, with «míos» / «guardados» / «de mí») is the strong listing cue. «¿Cuál fue mi
        último examen?» sets ``newest``.
    """
    normalized = normalize_spanish(message)
    closed = (
        _listing_cue(normalized) or _outline_cue(normalized) or _followup_cue(normalized, message)
    )
    if closed:
        return closed
    if closed := _newest_cue(normalized, message) or _all_cue(normalized, message):
        return closed
    if says := _says(normalized):
        det, kind, name, query = says
    elif match := _INSIDE.match(normalized):
        parts = _split_inside(message, match.group("rest"))
        if parts is None:
            return None
        det, kind, (name, query) = match.group("det"), match.group("type"), parts
    else:
        return None
    if not content_words(name):
        return None
    strength = CueStrength.STRONG if det == "mi" else CueStrength.WEAK
    return _cue(message, strength, kind, name, query)


def _surely_asks(message: str) -> bool:
    """Whether *message* is a question and not a story or a request with no mark: «Cuando llegué a
    casa…» and «cuéntame un chiste» carry neither a question mark nor an accented asking word."""
    if has_question_mark(message):
        return True
    if not _ACCENTED_ASKING.search(unicodedata.normalize("NFC", message).lower()):
        return False
    body = without_leading_fillers(normalize_spanish(message))
    return asks_a_question(message) or bool(_ASKING_AFTER_A_LINK.match(body))


def uncued_cue(message: str) -> DocumentCue | None:
    """Return the cue of a question that asks for no document, or ``None`` (ADR 0044 decision 1).

    The caller has already ruled out every closed branch and ``classify_document_cue``.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        A weak cue with no name, ``uncued`` set and the whole question as its query; ``None`` for
        a statement or a request («cuéntame un chiste»), and for a question with no word to look
        for («¿cómo estás?»).
    """
    if not _surely_asks(message):
        return None
    query = without_leading_fillers(normalize_spanish(message))
    aside = FRAMING_WORDS | COUNT_ONLY_FRAMING_WORDS | _SMALL_TALK_WORDS
    if not set(content_words(query)) - aside:
        return None
    return DocumentCue(
        strength=CueStrength.WEAK,
        named=(),
        query=query,
        specific=specific_words(message),
        term=defined_term(message),
        uncued=True,
    )


# «Iroko, lee esto» (Plan 0088 D-17): the closed shapes, folded, with the robot's name, a filler
# or «por favor» around them; nothing else may be said in the same turn.
_READING: Final = re.compile(
    r"^(?:(?:iroko|oye|a ver|por favor) )*"
    r"(?:lee esto|le esto|leeme esto|lee lo que dice|lee lo que tengo|lee este papel"
    r"|lee esta pantalla|que dice aqui|que dice aca)"
    r"(?: (?:iroko|por favor))*$"
)
# «sí, guárdalo»: the closed answer to the reading's offer (and ADR 0021's verb).
_KEEP: Final = re.compile(r"^(?:si )?guardalo(?: por favor)?$")


def is_reading_request(message: str) -> bool:
    """Whether *message* asks the robot to read aloud what is in front of the camera.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        ``True`` for «lee esto» (and the STT's «le esto»), «léeme esto», «lee lo que dice»,
        «lee lo que tengo», «lee este papel», «lee esta pantalla», «¿qué dice aquí / acá?»,
        each alone or with «Iroko», «oye», «a ver» or «por favor» around it (Plan 0089 D-10).
    """
    return bool(_READING.match(normalize_spanish(message)))


def is_keep_phrase(message: str) -> bool:
    """Whether *message* is «sí, guárdalo» (or «guárdalo», with or without «por favor»)."""
    return bool(_KEEP.match(normalize_spanish(message)))


class PaperAsk(StrEnum):
    """What a closed question about the paper just read asks (Plan 0090, ADR 0041 decision 4)."""

    AMOUNT = "amount"
    DUE_DATE = "due_date"
    SENDER = "sender"
    TOPIC = "topic"
    CONTENT = "content"
    # «¿Es grave?»: a question that asks to interpret, answered by a fixed phrase (decision 5).
    INTERPRET = "interpret"


_PAPERS: Final = "papel|carta|cuenta|boleta|receta|nota|hoja|aviso|factura|documento"
# Each closed question, folded and whole; «Iroko», «oye», «a ver» or «y» may open it and «Iroko»
# or «por favor» close it. Only asked while a paper waits (the route answers ``None`` otherwise).
_PAPER_QUESTIONS: Final = (
    (
        PaperAsk.AMOUNT,
        r"cuanto (?:tengo|hay) que pagar|cuanto (?:es|debo|sale|cobran)"
        r"|cual es el (?:total|monto)|cuanto es el (?:total|monto)",
    ),
    (
        PaperAsk.DUE_DATE,
        r"para cuando es|cuando vence|hasta cuando (?:tengo|hay) que pagar"
        r"|cuando (?:tengo|hay) que pagar(?:lo|la)?|cual es la fecha de vencimiento",
    ),
    (PaperAsk.SENDER, r"quien (?:me )?(?:lo|la) (?:manda|envia)|de quien es"),
    (PaperAsk.TOPIC, r"de que se trata|de que trata"),
    (PaperAsk.CONTENT, rf"que dice (?:el|la|esta|este) (?:{_PAPERS})|que mas dice|ahi dice algo"),
    (
        PaperAsk.INTERPRET,
        r"es grave|es normal|que significa|que quiere decir|que (?:tengo|debo) que tomar"
        r"|que me recomiendas",
    ),
)
_PAPER_PATTERNS: Final = tuple(
    (ask, re.compile(rf"^(?:(?:iroko|oye|a ver|y) )*(?:{shapes})(?: (?:iroko|por favor))*$"))
    for ask, shapes in _PAPER_QUESTIONS
)


def classify_paper_question(message: str) -> PaperAsk | None:
    """Return what a closed question about the paper asks, or ``None`` for any other message.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        The closed question (``¿cuánto tengo que pagar?``, ``¿para cuándo es?``, ``¿quién lo
        manda?``, ``¿de qué se trata?``, ``¿qué dice la carta?``, ``¿es grave?`` …), or ``None``.
    """
    normalized = normalize_spanish(message)
    for ask, pattern in _PAPER_PATTERNS:
        if pattern.match(normalized):
            return ask
    return None
