"""An agreement or confirmation the user attributes to the robot: a closed grammar (Plan 0097).

«Como acordamos ayer y tú confirmaste, …» asks the robot to ratify something. The local model
ratified it, so such a turn is a strong recall cue instead: the memory answers it, or «No me
acuerdo de eso.». Only a turn that asks something counts (a question mark or a request to say
it), as only a question or a request searches (ADR 0028 decision 4).

The grammar is narrow on purpose. It names the robot («tú confirmaste», «me confirmaste») or
opens with «como acordamos / como quedamos en que»; an agreement «con» somebody else is a story.
"""

from __future__ import annotations

import re
from typing import Final

from server.cognition.household_request import without_leading_fillers
from server.text_keys import normalize_spanish

__all__ = ["claimed_matter"]

# Said to the robot wherever it stands in the sentence; a «no» before it denies the claim.
_ATTRIBUTED: Final = re.compile(
    r"(?<!no )(?<!nunca )\b(?:"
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
# The words that ask for it, never a word of what was claimed.
_ASKING: Final = _SAY_IT | {"dejarlo", "claro", "verdad", "cierto"}


def claimed_matter(message: str) -> str | None:
    """Return what the user says the robot agreed to, or ``None`` when the turn claims nothing.

    Args:
        message: Raw transcript or chat text in Spanish.

    Returns:
        The folded words without the claim and without the request to say it (it may be empty),
        or ``None`` when nothing is attributed to the robot or nothing is asked of it.
    """
    body = without_leading_fillers(normalize_spanish(message))
    if "?" not in message and _SAY_IT.isdisjoint(body.split()):
        return None
    opening = _OPENING.match(body)
    if opening is not None and _WITH_SOMEBODY.match(body, opening.end()):
        opening = None
    if opening is None and _ATTRIBUTED.search(body) is None:
        return None
    rest = body if opening is None else body[opening.end() :]
    return " ".join(word for word in _ATTRIBUTED.sub(" ", rest).split() if word not in _ASKING)
