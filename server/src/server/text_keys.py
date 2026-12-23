"""One comparison for names and values, shared by every package (ADR 0024 decision 12).

A spoken «El Café» and an imported «café» must be one row, and «Joaquín» and «Joaquin» one
person. The folding lives here, at the top of ``server``, so both ``cognition`` and ``memory`` may
import it; it imports neither. So does the one change made to a document's text before it is
spoken: a web address is said as a link (Plan 0094).
"""

from __future__ import annotations

import re
import unicodedata

__all__ = [
    "ARTICLES",
    "GREETING_WORDS",
    "LINK_SPOKEN",
    "PERSON_WORDS",
    "comparison_key",
    "fold_name",
    "normalize_spanish",
    "say_links",
    "visible_text",
]

#: Articles a spoken object may begin with; the comparison key drops them.
ARTICLES = frozenset({"el", "la", "los", "las", "un", "una", "unos", "unas", "lo"})

#: Words that may open a sentence without attributing it to somebody else («hola Iroko, …»).
#: Shared by the memory grammars (``memory.lexicon``) and the change grammar of the cognitive core
#: (``cognition.memory_change``); defined here so the core imports no memory module.
GREETING_WORDS = frozenset(
    {"hola", "iroko", "oye", "dime", "escucha", "sabes", "que", "mira", "vamos", "ver", "es"}
)

#: Kinship, role and person words (``memory.lexicon`` re-exports them; Plan 0086 moved them
#: here so the cognitive core can name the person after one: «mi mejor amiga Canaria»).
PERSON_WORDS = frozenset(
    {
        "mama", "papa", "madre", "padre", "hermano", "hermana", "abuelo", "abuela", "tio",
        "tia", "primo", "prima", "suegro", "suegra", "cunado", "cunada", "nieto", "nieta",
        "sobrino", "sobrina", "novio", "novia", "marido", "mujer", "bebe", "nino", "nina",
        "familia", "jefe", "jefa", "amigo", "amiga", "vecino", "vecina", "companero",
        "companera", "colega", "profesor", "profesora", "maestro", "maestra", "doctor",
        "doctora", "medico", "medica", "persona", "gente",
    }
)  # fmt: skip

_NON_WORD_RUN = re.compile(r"[^\w]+", re.UNICODE)

#: What is said in place of a web address: a scam address is never read out (Plan 0094).
LINK_SPOKEN = "un enlace"
# An e-mail address is matched first, so it is left as it is. Then ``scheme://…``, and a dotted
# name with the port and path after it, which ``_as_said`` judges. The bounds keep the search
# linear on a long token.
_ADDRESS = re.compile(
    r"(?P<mail>(?<![\w.+-])[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+)"
    r"|(?P<url>[a-z][a-z0-9+.-]{0,30}://[^\s<>«»\"“”]+)"
    r"|(?<![\w@-])(?P<host>(?:[\w-]+\.)+[\w-]+)"
    r"(?P<rest>(?::\d{1,5})?(?:[/?#][^\s<>«»\"“”]*)?)",
    re.IGNORECASE,
)
# Endings that make a bare name an address; any other needs a «/path» after it.
_DOMAIN_ENDINGS = frozenset({"com", "net", "org", "info", "edu", "gov", "gob", "cl"})
# What closes the sentence around an address, not the address.
_AFTER_ADDRESS = ".,;:!?…)]}'\u2019»\u201d\""


def fold_name(name: str) -> str:
    """Return an accent- and case-insensitive form of *name*, its spaces kept.

    Whisper drops accents unpredictably ("Joaquín" → "Joaquin"); without folding, each variant
    would become a separate entity.

    Args:
        name: A person's, a pet's or a predicate's name.

    Returns:
        The name without combining accents, case-folded.
    """
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def normalize_spanish(message: str) -> str:
    """Fold accents/case and collapse punctuation for closed Spanish matching.

    NFD-decomposes, strips combining accents, casefolds, replaces each
    non-word run with one space, then trims — so surrounding punctuation and
    inconsistent whitespace never affect classification. The cognitive core's closed
    grammars and the memory layer's (ADR 0021) fold text the same way through it.

    Args:
        message: Raw transcript or chat text.

    Returns:
        The folded text: lower case, no accents, words separated by single spaces.
    """
    decomposed = unicodedata.normalize("NFD", message)
    stripped = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    ).casefold()
    return _NON_WORD_RUN.sub(" ", stripped).strip()


def visible_text(text: str) -> str:
    """*text* without invisible format characters (a zero-width space splits no word)."""
    return "".join(character for character in text if unicodedata.category(character) != "Cf")


def _is_address(host: str, rest: str) -> bool:
    """Whether a dotted name is a web address: «www.…», a known ending, or a path after it."""
    name = host.casefold()
    ending = name.rsplit(".", 1)[-1]
    if name.lstrip("-_").startswith("www.") or ending in _DOMAIN_ENDINGS:
        return True
    # «12.5/100» and «c.c/kg» are no address: a domain ends in two letters or more.
    path = rest.lstrip(":0123456789")
    return path.startswith("/") and len(ending) > 1 and ending.isalpha()


def _as_said(match: re.Match[str]) -> str:
    """One match as it is spoken: an address becomes a link, anything else stays."""
    found = match.group()
    if match["mail"]:
        return found
    address = found.rstrip(_AFTER_ADDRESS)
    if match["url"] is None and not _is_address(match["host"], address[len(match["host"]) :]):
        return found
    return f"{LINK_SPOKEN}{found[len(address) :]}"


def say_links(text: str) -> str:
    """*text* as it is spoken: each web address said as «un enlace» (Plan 0094).

    An address is ``scheme://…``, ``www.…``, a bare domain ending in one of ``_DOMAIN_ENDINGS``,
    or any other domain with a «/path» after it; an e-mail address is left as it is. The
    punctuation that closes the sentence stays. Only what is spoken goes through here: stored
    text, search and the guards read the original.

    Args:
        text: Text of a document about to be spoken.

    Returns:
        The text with its addresses replaced, invisible characters removed; *text* itself when
        it holds no address.
    """
    visible = visible_text(text)
    said = _ADDRESS.sub(_as_said, visible)
    return text if said == visible else said


def comparison_key(phrase: str) -> str:
    """Return the key two phrases are compared by: folded, without a leading article.

    Known limit (pinned by a test): punctuation is dropped, so «C++» and «C#» collide. A caller
    whose key comes out empty compares the phrases exactly instead.

    Args:
        phrase: A spoken or written object ("El Café").

    Returns:
        The folded words without leading articles ("cafe"); empty when nothing remains.
    """
    words = normalize_spanish(phrase).split()
    while words and words[0] in ARTICLES:
        words.pop(0)
    return " ".join(words)
