"""The closed shapes of a definition question and of a sentence that defines a term (Plan 0094).

«¿Qué es un relé?» names one word the whole document repeats, so every sentence that says it
ties, and the hit order used to decide. A sentence that defines the term goes first: «Un relé es
un interruptor…», «relé (…) [3] consiste en…»; «relé es activado…» does not define. Pure text,
no model and no I/O; nothing here logs a text.
"""

from __future__ import annotations

from functools import lru_cache
import re
from typing import Final
import unicodedata

from server.cognition.recall_cues import content_words
from server.text_keys import normalize_spanish, visible_text

__all__ = ["QUESTION_VERBS", "defined_term", "defines"]

#: The verbs a definition question is asked with: no sentence answers it by repeating them.
QUESTION_VERBS: Final = frozenset({"son", "significa", "significan", "quiere", "quieren", "decir"})

_DETERMINER: Final = r"(?:un|una|unos|unas|el|la|los|las)"
# Read on the folded question («que es un rele segun mis documentos»).
_QUESTION: Final = re.compile(
    r"(?:^| )que (?:es|son|significan?|quieren? decir)"
    rf"(?: {_DETERMINER})? (?P<term>.+)$"
)
# Where the question stops naming the term and says where to look.
_WHERE: Final = re.compile(
    r" (?:segun|(?:en|de) (?:mis?|el|la|los|las) (?:documentos?|documentacion|manual|papeles))\b.*$"
)
# A «term» that opens like this points at something said before («¿qué es eso?»).
_POINTING: Final = frozenset({"lo", "eso", "esto", "aquello"})
#: What must follow the term: «es / son» with a determiner, or a defining verb.
_DEFINING: Final = (
    r"(?:(?:es|son) (?:un|una|unos|unas|el|la|los|las|aquel|aquella)"
    r"|significan?|se definen? como|consisten? en|se refieren? al?)(?!\w)"
)
# Words before the term that make it part of something else («la bobina del relé es un…») or of
# a clause («si el relé es el antiguo»).
_OF_ANOTHER: Final = re.compile(
    r"(?<!\w)(?:de|del|al|a|en|con|para|por|sin|sobre|entre|segun|desde|hacia|si|que|cuando"
    r"|aunque|porque)"
    r"(?: (?:un|una|unos|unas|el|la|los|las|este|esta|estos|estas|ese|esa|su|sus|cada|mi|tu))? $",
    re.IGNORECASE,
)
# The term as the object of an infinitive («usar un relé es una buena idea»). The determiner must
# be in lower case, so a heading ending like one («Buzzer Un buzzer es…») is not taken for it.
_OF_A_VERB: Final = re.compile(
    r"\b\w+(?i:ar|er|ir)(?i:l[oa]s?|se)? (?:un|una|unos|unas|el|la|los|las|este|esta|su) $"
)


def defined_term(question: str) -> tuple[str, ...] | None:
    """The words of the term a definition question asks about, folded; else ``None``.

    Args:
        question: The question as transcribed, or a document cue's query.

    Returns:
        The words of X in «qué es / qué son / qué significa / qué quiere decir X», a determiner
        before it and the «según…» or «en el manual…» after it left out.
    """
    match = _QUESTION.search(normalize_spanish(question))
    if match is None:
        return None
    term = _WHERE.sub("", match["term"])
    words = tuple(term.split())
    if words[0] in _POINTING or not content_words(term):
        return None
    return words


def _forms(word: str) -> str:
    """*word* as a pattern that also takes its plural or singular («sensor», «sensores»)."""
    forms = {word, f"{word}s", f"{word}es"}
    if word.endswith("s"):
        forms.add(word[:-1])
    if word.endswith("es"):
        forms.add(word[:-2])
    longest_first = sorted((form for form in forms if form), key=len, reverse=True)
    return f"(?:{'|'.join(map(re.escape, longest_first))})"


@lru_cache(maxsize=32)
def _pattern(term: tuple[str, ...]) -> re.Pattern[str]:
    words = r"[\s-]+".join(map(_forms, term))
    # A parenthesis or a «[n]» mark may stand between the term and what defines it.
    return re.compile(
        rf"(?<![\w-]){words}(?![\w-])(?: ?(?:\([^()]*\)|\[\d+\]))* {_DEFINING}", re.IGNORECASE
    )


def _unaccented(text: str) -> str:
    """*text* without accents or invisible characters, whitespace collapsed, its case kept."""
    decomposed = unicodedata.normalize("NFKD", visible_text(text))
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


def defines(sentence: str, term: tuple[str, ...]) -> bool:
    """Whether *sentence* defines *term*, as written or in its plural or singular.

    The definition may start mid-sentence, after a heading word («Relés Un relé es un…»). A term
    that belongs to something else («del relé es…», «usar un relé es…») or to a clause («si el
    relé es…»), and one inside a question, is no definition.
    """
    plain = _unaccented(sentence)
    for match in _pattern(term).finditer(plain):
        before = plain[: match.start()]
        asked = before.rfind("¿") > before.rfind("?")
        if not (asked or _OF_ANOTHER.search(before) or _OF_A_VERB.search(before)):
            return True
    return False
