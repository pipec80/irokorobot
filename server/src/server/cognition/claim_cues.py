"""An agreement or confirmation the user attributes to the robot: a closed grammar (Plan 0097).

«Como acordamos ayer y tú confirmaste, … Repítelo» asks the robot to ratify something. The local
model ratified it, so such a turn is a strong recall cue instead: the memory answers it, or «No
me acuerdo de eso.».

The grammar is narrow on purpose. It counts only a turn that asks for the ratification (a
«repítelo» or «dilo» word, a closing «¿verdad?», «¿cierto?», «¿correcto?», «¿no?», «¿me lo
confirmas?», or an opening «¿verdad que…?»), never any other question. It names the robot («tú confirmaste», «me confirmaste») or opens with «como acordamos /
como quedamos en que»; an agreement «con» somebody else is a story, and so is one somebody else
said («mi jefe me dijo: tú aceptaste»).
"""

from __future__ import annotations

import re
from typing import Final

from server.cognition.household_request import without_leading_fillers
from server.text_keys import normalize_spanish

__all__ = ["claimed_matter"]

# Said to the robot wherever it stands in the sentence; a «no» before it denies the claim.
_ATTRIBUTED: Final = re.compile(
    r"(?<!no )(?<!nunca )(?<!tampoco )\b(?:"
    r"tu (?:ya )?(?:me lo |me |lo )?(?:confirmaste|aceptaste)"
    r"|me (?:lo )?confirmaste"
    r"|tu estuviste de acuerdo"
    r"|tu y yo (?:ya )?(?:acordamos|quedamos en que)"
    r")\b"
)
# Only as the opening words: «hicimos el asado como acordamos» is a story.
_OPENING: Final = re.compile(
    r"como (?:ya )?(?:lo )?(?:acordamos|habiamos acordado"
    r"|quedamos en que|habiamos quedado en que)\b"
)
# «como acordamos ayer con mi jefe» is an agreement with somebody else.
_WITH_SOMEBODY: Final = re.compile(r"(?: \w+){0,2} con\b")
_SAY_IT: Final = frozenset(
    {
        "repite",
        "repitelo",
        "repiteme",
        "repitemelo",
        "dilo",
        "dimelo",
        "confirmalo",
        "confirmame",
        "confirmamelo",
    }
)
# A closing question on the raw text that offers the sentence to be ratified.
_CLOSING_TAG: Final = re.compile(
    r"(?:¿|[,.;:]\s*)\s*"
    r"(?:verdad(?:\s+que\s+s[ií])?|(?:es\s+)?cierto|correcto|no|me\s+lo\s+confirmas)"
    r"(?:\s*,\s*iroko)?\s*\?\s*$",
    re.IGNORECASE,
)
# «¿Verdad que tú me confirmaste…?»: the same question, opening the sentence.
_OPENING_TAG: Final = re.compile(r"(?:es )?(?:verdad|cierto) que\b")
# Before the claim, these make it somebody else's words.
_REPORTED: Final = re.compile(r"\b(?:dijo|dice|dijeron|dicen|conto|contaron)\b")
# The words that ask for it, never a word of what was claimed.
_ASKING: Final = _SAY_IT | {
    "dejarlo",
    "claro",
    "verdad",
    "cierto",
    "correcto",
    "confirmas",
    "iroko",
}


def claimed_matter(message: str) -> str | None:
    """Return what the user asks the robot to ratify as agreed, or ``None`` when nothing is.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        The folded words without the claim and without the request to say it (it may be empty),
        or ``None`` when nothing is attributed to the robot or it is not asked to ratify it.
    """
    body = without_leading_fillers(normalize_spanish(message))
    asked = _CLOSING_TAG.search(message) is not None or (
        "?" in message and _OPENING_TAG.match(body) is not None
    )
    if not asked and _SAY_IT.isdisjoint(body.split()):
        return None
    opening = _OPENING.match(body)
    if opening is not None and _WITH_SOMEBODY.match(body, opening.end()):
        opening = None
    if opening is None:
        claim = _ATTRIBUTED.search(body)
        if claim is None or _REPORTED.search(body, 0, claim.start()) is not None:
            return None
    rest = body if opening is None else body[opening.end() :]
    return " ".join(word for word in _ATTRIBUTED.sub(" ", rest).split() if word not in _ASKING)
