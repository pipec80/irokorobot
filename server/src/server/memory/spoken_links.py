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
# The endings that make a bare name an address: none is a Spanish word or a unit. Punycode
# («xn--…») counts too.
_ENDINGS: Final = frozenset(
    {"com", "net", "org", "edu", "gov", "gob", "cl", "ar", "mx", "pe", "br", "uy", "ru",
     "xyz", "shop", "site", "ly", "io", "tk", "icu", "biz"}
)  # fmt: skip
# These are everyday words or units too, so they end only a name led by «scheme://» or «www.».
_LED_ENDINGS: Final = _ENDINGS | {"info", "online", "app", "es", "co", "eu", "us", "tv", "me"}
# Potassium and sodium chloride, not sites.
_SALTS: Final = frozenset({"k.cl", "na.cl"})
# A label that is one of these is a word of the text, not of a name with no listed ending.
_CAUTION_LABELS: Final = frozenset({"no", "ni", "sin", "salvo", "nunca", "excepto", "solo"})

# Where an address may start: an e-mail's «local@», «scheme://» (with its user) or a dotted name.
# The bounds keep the search linear on a long token.
_START: Final = re.compile(
    r"(?<![\w@-])"
    r"(?:(?P<mail>[\w.+-]{1,64}@)|(?P<scheme>[a-z][a-z0-9+.-]{0,30}://(?:[^\s/@<>,;]{0,100}@)?))?"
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
    r"|[.,;:!?…)\]](?![-_]*[^\W_]))*",
    re.IGNORECASE,
)
_IPV4: Final = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
# What closes the sentence around an address, not the address.
_MARKS: Final = re.compile(r"[.,;:!?…)\]}]*")
_AFTER_ADDRESS: Final = ".,;:!?…)]}'\u2019»\u201d\""
# After these no space is added: the text already closes there.
_CLOSERS: Final = "'\u2019»\u201d\""


def _ends_host(labels: list[str], index: int, endings: frozenset[str]) -> bool:
    """Whether ``labels[index]`` ends a host. A capital opens a sentence («50 mg.Info»)
    unless the name is all in capitals."""
    label = labels[index]
    if label[0].isupper() and not (label.isupper() and labels[index - 1].isupper()):
        return False
    name = label.casefold()
    return name in endings or name.startswith("xn--")


def _host_length(name: str, *, led: bool) -> int:
    """How many characters of *name* are the host; ``0`` when it is no address.

    It ends at a listed ending, or at the last of several («gob.cl», «com.ar»). With none, only a
    name *led* by «scheme://» or «www.» is a host, up to a caution word or a label that starts
    with a capital after a lower-case one. A last label holds no «-»: what follows it is text.
    """
    labels = name.split(".")
    if led:  # «x.cl-No» ends as «x.cl» does
        last, sign, _ = labels[-1].partition("-")
        if len(labels) > 1 and sign and last and last.casefold() != "xn":
            labels[-1] = last
    if not led and name.casefold() in _SALTS:
        return 0
    endings = _LED_ENDINGS if led else _ENDINGS
    first_free = 2 if labels[0].casefold() == "www" else 1  # the name itself is never a word
    count = 0
    for index in range(1, len(labels)):
        if _ends_host(labels, index, endings):
            count = index + 1
            break
        new_sentence = labels[index][0].isupper() and labels[index - 1].islower()
        if (new_sentence or labels[index].casefold() in _CAUTION_LABELS) and index >= first_free:
            count = index if led else 0
            break
    else:
        count = len(labels) if led else 0
    while 0 < count < len(labels) and _ends_host(labels, count, _ENDINGS):
        count += 1
    return len(".".join(labels[:count]))


def _address_end(text: str, found: re.Match[str]) -> int | None:
    """Where the address starting at *found* ends; ``None`` when it is no address."""
    name = found["name"]
    if found["mail"]:  # an e-mail is left as written unless a path or a query follows it
        path = _PATH.match(text, found.end())
        return path.end() if path else None
    led = found["scheme"] is not None or name.casefold().startswith("www.")
    kept = _host_length(name, led=led)
    if not kept and not _IPV4.fullmatch(name):
        return None
    end = found.start("name") + (kept or len(name))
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
