"""The one change made to a document's text before it is spoken: a web address is said as a link.

A scam address is never read out (Plan 0094). Only what is spoken goes through here: stored text,
search and the guards read the original. A link never swallows the words after it: an address
ends where punctuation glued to it opens a clause («…/a.Salvo si tiene fiebre»), and
``keeps_cautions`` is the second net that every caution word was said. Pure text, no I/O; nothing
here logs a text.
"""

from __future__ import annotations

from collections import Counter
import re
from typing import Final

from server.memory.document_sections import LEAD_MARKERS, RUN_MARKERS, TRAILING_OPENERS
from server.text_keys import fold_name, visible_text

__all__ = ["CAUTION_PATTERNS", "LINK_SPOKEN", "keeps_cautions", "say_links"]

#: What is said in place of a web address.
LINK_SPOKEN: Final = "un enlace"
#: An exception or a negation that must never be lost (patterns, as written).
CAUTION_PATTERNS: Final = (
    "no", "nunca", "jam[aá]s", "tampoco", "ni", "sin", "excepto", "salvo", "a menos que",
)  # fmt: skip
# Endings that make a bare name an address; any other needs a path, a query or a port after it.
_DOMAIN_ENDINGS: Final = frozenset({"com", "net", "org", "info", "edu", "gov", "gob", "cl"})
# What closes the sentence around an address, not the address.
_AFTER_ADDRESS: Final = ".,;:!?…)]}'\u2019»\u201d\""
_IPV4: Final = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")

# A word followed by none of these stands on its own: it is not a piece of an address.
_WHOLE: Final = r"(?![\w/=&%@#_+~-]|\.\w)"
_ACCENTED: Final = {"a": "á", "e": "é", "i": "í", "o": "ó", "u": "ú"}


def _loose(phrase: str) -> str:
    """A folded phrase as a pattern that takes its accents, composed or not."""
    return "".join(
        f"[{char}{_ACCENTED[char]}]\u0301?"
        if char in _ACCENTED
        else r"\s+"
        if char == " "
        else char
        for char in phrase
    )


# Every phrase that opens an exception or a negation, the longest first.
_PHRASES: Final = "|".join(
    map(
        _loose,
        sorted(
            {*TRAILING_OPENERS, *LEAD_MARKERS, *RUN_MARKERS, "tampoco", "ni", "sin"},
            key=lambda phrase: (-len(phrase), phrase),
        ),
    )
)
_CAUTION_PHRASE: Final = rf"(?:(?:y|{_loose('eso si')}|ojo)\s+)*(?:{_PHRASES}){_WHOLE}"
# A new sentence: a capital and lower-case letters («Además»), never a domain ending («.Com»).
_NEW_SENTENCE: Final = (
    rf"(?-i:(?!(?i:{'|'.join(sorted(_DOMAIN_ENDINGS))}){_WHOLE})"
    rf"[A-ZÁÉÍÓÚÑÜ][a-záéíóúñü\u0301]+{_WHOLE})"
)
# Where an address ends although no space follows it: a closing mark glued to a new sentence or
# a caution phrase, or any other sign that is no part of an address glued to a caution phrase.
_CLOSING: Final = r"[.,;:!?…)]"
_OTHER_SIGN: Final = r"[^\s\w/=&%@#_+~\-.,;:!?…)]"
_STOP: Final = (
    rf"(?:{_CLOSING}(?={_NEW_SENTENCE}|{_CAUTION_PHRASE})|{_OTHER_SIGN}(?={_CAUTION_PHRASE}))"
)
_GLUE: Final = rf"(?P<glue>{_CLOSING}(?={_NEW_SENTENCE}|{_CAUTION_PHRASE})|(?={_OTHER_SIGN}{_CAUTION_PHRASE}))?"
_BODY: Final = rf"(?:(?!{_STOP})[^\s<>«»\"“”])"
# A dot of the name itself ends it only before a caution phrase, or after a known ending before a
# new sentence («x.com.Además»): a capital label («www.Canario.Example») is still the address.
_AFTER_ENDING: Final = "|".join(rf"(?<={ending})" for ending in sorted(_DOMAIN_ENDINGS))
_LABEL_DOT: Final = rf"(?!\.{_CAUTION_PHRASE}|(?:{_AFTER_ENDING})\.{_NEW_SENTENCE})\."
# An e-mail address is matched first, so it is left as it is unless a path or a query follows it.
# Then ``scheme://…``, and a dotted name with the port and path after it, which ``_is_address``
# judges. The bounds keep the search linear on a long token.
_ADDRESS: Final = re.compile(
    rf"(?:(?P<mail>(?<![\w.+-])[\w.+-]{{1,64}}@[\w-]+(?:{_LABEL_DOT}[\w-]+)+)"
    rf"(?P<mail_rest>(?:(?!{_STOP})[/?#]{_BODY}*)?)"
    rf"|(?P<url>[a-z][a-z0-9+.-]{{0,30}}://{_BODY}+)"
    rf"|(?<![\w@-])(?P<host>[\w-]+(?:{_LABEL_DOT}[\w-]+)+)"
    rf"(?P<rest>(?::\d{{1,5}})?(?:(?!{_STOP})[/?#]{_BODY}*)?))"
    rf"{_GLUE}",
    re.IGNORECASE,
)
# A caution word that stands on its own, not as a piece of an address.
_KEPT: Final = re.compile(rf"(?<![\w/=&%@#_+~-]){_CAUTION_PHRASE}", re.IGNORECASE)


def _is_address(host: str, rest: str) -> bool:
    """Whether a dotted name is a web address: «www.…», a known ending, or a path, a query or a
    port after an ending of letters (or a path or a port after an IPv4 number)."""
    name = host.casefold()
    ending = name.rsplit(".", 1)[-1]
    if name.lstrip("-_").startswith("www.") or ending in _DOMAIN_ENDINGS:
        return True
    if _IPV4.fullmatch(name):
        return rest.startswith(("/", ":"))
    if not rest.startswith(("/", "?", "#", ":")):
        return False
    # «12.5/100» and «c.c/kg» are no address: an ending has two letters or more.
    return ending.startswith("xn--") or (len(ending) > 1 and ending.isalpha())


def _as_said(match: re.Match[str]) -> str:
    """One match as it is spoken: an address becomes a link, anything else stays."""
    found = match.group()
    glue = match["glue"]
    written = found[: len(found) - len(glue or "")]
    address = written.rstrip(_AFTER_ADDRESS)
    if match["mail"] is not None:
        is_link = len(address) > len(match["mail"])
    else:
        is_link = match["url"] is not None or _is_address(
            match["host"], address[len(match["host"]) :]
        )
    if not is_link:
        return found
    space = "" if glue is None else " "  # the words glued after the link are said apart
    return f"{LINK_SPOKEN}{written[len(address) :]}{glue or ''}{space}"


def say_links(text: str) -> str:
    """*text* as it is spoken: each web address said as «un enlace».

    An address is ``scheme://…``, ``www.…``, a bare domain ending in one of ``_DOMAIN_ENDINGS``,
    or any other name with a path, a query, a fragment or a port after it (an IPv4 number needs a
    path or a port; an e-mail address a path, a query or a fragment). The punctuation that closes
    the sentence stays, and so does every word glued after it. Known limit: a bare name with an
    unlisted ending and nothing after it («estafa.shop») is read as written.

    Args:
        text: Text of a document about to be spoken.

    Returns:
        The text with its addresses replaced, invisible characters removed; *text* itself when
        it holds no address.
    """
    visible = visible_text(text)
    said = _ADDRESS.sub(_as_said, visible)
    return text if said == visible else said


def _cautions(text: str) -> Counter[str]:
    return Counter(" ".join(fold_name(found).split()) for found in _KEPT.findall(text))


def keeps_cautions(original: str, said: str) -> bool:
    """Whether every caution word of *original* that stands on its own is still in *said*.

    Args:
        original: A quotation as the document writes it.
        said: The same quotation as ``say_links`` words it.

    Returns:
        ``False`` when an exception or a negation was lost: nothing of it may then be quoted.
    """
    return not _cautions(visible_text(original)) - _cautions(said)
