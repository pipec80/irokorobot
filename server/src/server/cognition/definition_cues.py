"""The closed shapes of a definition question and of a sentence that defines a term (Plan 0094).

«¿Qué es un relé?» names one word the whole document repeats, so every sentence that says it
ties, and the hit order used to decide. A sentence that defines the term goes first: «Un relé es
un interruptor…», «relé (…) [3] consiste en…»; «relé es activado…» does not define. Both shapes
are strict: a question or a sentence in doubt is left as it was. Pure text, no model and no I/O;
nothing here logs a text.
"""

from __future__ import annotations

from functools import lru_cache
import re
from typing import Final
import unicodedata

from server.cognition.document_types import DOCUMENT_TYPES
from server.cognition.recall_cues import content_words
from server.text_keys import normalize_spanish, visible_text

__all__ = ["defined_term", "defines"]

_DETERMINERS: Final = "un|una|unos|unas|el|la|los|las"

# --- the question, read folded («segun mi documentacion que es un rele») --------------------------
_FILLERS: Final = r"(?:(?:iroko|oye|por favor|a ver|y|dime) )*"
# A word of a document's name: never «que», a determiner, a pronoun or a verb of saying or knowing.
_NAME: Final = (
    rf"(?!(?:{_DETERMINERS}|lo|algo|hay|que|es|son|me|te|se|no|ni|a|como|cuando|donde|cual|cuanto"
    r"|dice|dicen|dijo|dijeron|decia|decian|diga|digan|pone|ponen|explica|explican|cuenta|cuentan"
    r"|indica|indican|menciona|muestra|ensena|sabes|sabe|saben|creo|cree|creen|parece|pienso"
    r"|piensa|asegura|afirma|advierte|avisa|aclara|recomienda)(?!\w))\w+"
)
_OF: Final = rf"(?: (?:de|del|para)(?: (?:el|la|los|las))? {_NAME}){{0,2}}"
# A collection («mis documentos») takes no name of its own; a type («el manual básico») does.
_SOURCE: Final = (
    rf"(?:(?:documentacion|documentos|papeles){_OF}"
    rf"|(?:{'|'.join(DOCUMENT_TYPES)})(?: {_NAME})?{_OF}(?: \d+)?)"
)
# Where to look, said before the question. No preposition may stand right before «qué».
_FRAMING: Final = (
    rf"(?:segun|(?:busca(?:me)? )?en) (?:mis?|el|la|los|las) {_SOURCE}"
    r"(?<! de)(?<! del)(?<! para)(?<! por)(?<! a)(?<! en)(?<! con)(?<! sin)(?<! sobre) "
)
_QUESTION: Final = re.compile(
    rf"^{_FILLERS}(?:{_FRAMING}{_FILLERS})?que (?:es|son|significan?|quieren? decir)"
    rf"(?: (?:{_DETERMINERS}))? (?P<term>.+?)(?: (?:iroko|por favor))*$"
)
# Where the question stops naming the term and says where to look.
_WHERE: Final = re.compile(
    r" (?:segun|(?:en|de) (?:mis?|el|la|los|las) (?:documentos?|documentacion|manual|papeles)"
    r"|del (?:documento|manual))(?!\w).*$"
)
# A «term» that opens like this points at something said before («¿qué es eso?»).
_POINTING: Final = frozenset({"lo", "eso", "esto", "aquello"})

# --- the sentence, read without accents, its case kept --------------------------------------------
#: What must follow the term: «es / son» with a determiner, or a defining verb. «Es el que
#: falla» and «es una vez al día» say something else.
_DEFINING: Final = (
    r"(?:(?:es|son) (?:un|una|unos|unas|el|la|los|las|aquel|aquella)(?!\w)"
    r"(?! que(?!\w)| (?:\w+ )?(?:vez|veces)(?!\w))"
    r"|(?:significan?|se definen? como|consisten? en|se refieren? al?)(?!\w))"
)
# Where a term may stand: at the start of the sentence or of a clause, a determiner before it or
# not; or after a heading word and its capitalised determiner («Relés Un relé es…»).
_AT_START: Final = re.compile(
    rf"(?:(?:^|[.:;,()\[\]!?])\W*(?:(?i:{_DETERMINERS}) )?"
    r"|\w\W* (?:Un|Una|Unos|Unas|El|La|Los|Las|UN|UNA|UNOS|UNAS|EL|LA|LOS|LAS) )$"
)
_CLAUSE: Final = re.compile(r"[.:;,()\[\]!?]")
_NEGATION: Final = re.compile(r"(?<!\w)(?:no|ningun|ninguna|tampoco)(?!\w)", re.IGNORECASE)


def defined_term(question: str) -> tuple[str, ...] | None:
    """The words of the term a definition question asks about, folded; else ``None``.

    Args:
        question: The whole question as transcribed.

    Returns:
        The words of X when the question **is** «qué es / qué son / qué significa / qué quiere
        decir X»: before it only an address or filler word and one framing that says where to
        look («según el manual del farol», «en mis papeles»). A determiner before X and the
        «según…» or «en el manual…» after it are left out.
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

    The term must open the sentence or a clause, alone or after a determiner («Relés Un relé es
    un…» after a heading word too): part of a longer name («el módulo relé es…») is not it. A
    negation that governs it («tampoco el relé es…») and a question are no definition.
    """
    plain = _unaccented(sentence)
    for match in _pattern(term).finditer(plain):
        before = plain[: match.start()]
        if before.rfind("¿") > before.rfind("?") or not _AT_START.search(before):
            continue
        if not _NEGATION.search(_CLAUSE.split(before)[-1]):
            return True
    return False
