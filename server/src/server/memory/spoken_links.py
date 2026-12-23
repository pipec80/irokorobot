"""The one change made to a document's text before it is spoken: a web address is said as a link.

A scam address is never read out (Plan 0094). Only what is spoken goes through here: stored text,
search and the guards read the original. One principle: when in doubt the address ends and the
text is said; a scrap of a path left audible is harmless, a lost word is not. Pure text, no I/O;
nothing here logs a text.
"""

from __future__ import annotations

import re
from typing import Final

from server.text_keys import visible_text

__all__ = ["LINK_SPOKEN", "say_links"]

#: What is said in place of a web address.
LINK_SPOKEN: Final = "un enlace"
# The endings that make a bare name an address: none is a Spanish word or a unit («.es», «.de»,
# «.no», «.co», «.cc» are left out on purpose). Punycode («xn--…») counts too.
_ENDINGS: Final = frozenset(
    {"com", "net", "org", "info", "edu", "gov", "gob", "cl", "ar", "mx", "pe", "br", "uy", "ru",
     "xyz", "shop", "online", "site", "ly", "app", "io", "tk", "icu", "biz"}
)  # fmt: skip
# A label that is one of these is a word of the text, not of a name with no listed ending.
_CAUTION_LABELS: Final = frozenset({"no", "ni", "sin", "salvo", "nunca", "excepto", "solo"})

# Where an address may start: an e-mail's «local@», «scheme://» (with its user) or a dotted name.
# The bounds keep the search linear on a long token.
_START: Final = re.compile(
    r"(?<![\w@-])"
    r"(?:(?P<mail>[\w.+-]{1,64}@)|(?P<scheme>[a-z][a-z0-9+.-]{0,30}://(?:[^\s/@<>]{0,100}@)?))?"
    r"(?P<name>[\w-]+(?:\.(?!www\.)[\w-]+){0,20})",  # «antes.www.…» starts at «www»
    re.IGNORECASE,
)
_PORT: Final = re.compile(r":\d{4,5}(?![^\W_]|[.,]\d)")  # fewer digits may be a dose («:20 gotas»)
# A path, a fragment or a query «?name=». It ends at any sign that is not listed here, and at a
# punctuation mark glued to a letter or a digit (a full stop before a file extension aside).
_PATH: Final = re.compile(
    r"(?:[/#]|\?(?=[\w%-]+=))"
    r"(?:[\w\-~%&=+@$#/]|\?(?=[\w%-]+=)"
    r"|\.(?=(?:html?|php|aspx|pdf|jpe?g|png|gif)(?![^\W_]))"
    r"|[.,;:!?…)\]](?![^\W_]))*",
    re.IGNORECASE,
)
_IPV4: Final = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
# What closes the sentence around an address, not the address.
_MARKS: Final = re.compile(r"[.,;:!?…)\]}]*")
_AFTER_ADDRESS: Final = ".,;:!?…)]}'\u2019»\u201d\""
# After these no space is added: the text already closes there.
_CLOSERS: Final = "'\u2019»\u201d\""


def _listed(label: str) -> bool:
    name = label.casefold()
    return name in _ENDINGS or name.startswith("xn--")


def _host_labels(labels: list[str], *, led: bool) -> int:
    """How many of *labels* are the host; ``0`` when they are no address.

    It ends at a listed ending, or at the last of several («gob.cl», «com.ar»). With none, only a
    name *led* by «scheme://» or «www.» is a host, up to a caution word or a label that starts
    with a capital after a lower-case one.
    """
    listed = [index for index in range(1, len(labels)) if _listed(labels[index])]
    if listed:
        end = listed[0] + 1
        while end in listed:
            end += 1
        return end
    if not led:
        return 0
    first_free = 2 if labels[0].casefold() == "www" else 1  # the name itself is never a word
    for index in range(first_free, len(labels)):
        new_sentence = labels[index][0].isupper() and labels[index - 1].islower()
        if new_sentence or labels[index].casefold() in _CAUTION_LABELS:
            return index
    return len(labels)


def _address_end(text: str, found: re.Match[str]) -> int | None:
    """Where the address starting at *found* ends; ``None`` when it is no address."""
    name = found["name"]
    if found["mail"]:  # an e-mail is left as written unless a path or a query follows it
        path = _PATH.match(text, found.end())
        return path.end() if path else None
    labels = name.split(".")
    led = found["scheme"] is not None or (len(labels) > 1 and labels[0].casefold() == "www")
    kept = _host_labels(labels, led=led)
    if not kept and not _IPV4.fullmatch(name):
        return None
    end = found.start("name") + len(".".join(labels[: kept or len(labels)]))
    port = _PORT.match(text, end)
    path = _PATH.match(text, port.end() if port else end)
    if not kept and not (port or (path and path[0].startswith("/"))):
        return None  # a bare IPv4 alone is a number
    if path:
        return path.end()
    return port.end() if port else end


def say_links(text: str) -> str:
    """*text* as it is spoken: each web address said as «un enlace».

    An address starts with ``scheme://`` or ``www.``, or is a bare name with a listed ending
    (``_ENDINGS``), or an IPv4 number with a port or a path; an e-mail address is one only with a
    path or a query after it. Words glued after an address are said, after a space.
    Known limits (in doubt the text is said): a bare name with any other ending is read as written,
    path and all; «https://x.no/a» leaves «no/a» audible, «https://y.Otro.zz/a» «Otro.zz/a».

    Args:
        text: Text of a document about to be spoken.

    Returns:
        The text with its addresses replaced, invisible characters removed; *text* itself when
        it holds no address.
    """
    visible = visible_text(text)
    parts: list[str] = []
    done = position = 0
    while found := _START.search(visible, position):
        end = _address_end(visible, found)
        if end is None:
            position = found.end()
            continue
        end = found.start() + len(visible[found.start() : end].rstrip(_AFTER_ADDRESS))
        parts += (visible[done : found.start()], LINK_SPOKEN)
        closing = _MARKS.match(visible, end)
        after = closing.end() if closing else end
        following = visible[after : after + 1]
        if following and not following.isspace() and following not in _CLOSERS:
            parts += (visible[end:after], " ")  # what follows is said apart
            end = after
        done = position = end
    return "".join((*parts, visible[done:])) if parts else text
