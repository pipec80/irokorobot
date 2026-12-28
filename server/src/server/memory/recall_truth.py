"""Say when a quoted taste is no longer so (ADR 0032 decision 4, Plan 0097).

The diary is never edited, so «¿qué te dije que me gusta?» quoted a corrected taste as current.
The recall answer is followed by the change, read from the owner's own ordinary taste history
under the audit row of that recall. Nothing here logs a value.
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import TYPE_CHECKING, Final

from server.memory.lexicon import (
    ARTICLES,
    CHANGE_ENDED,
    CHANGE_ENDED_NOTE,
    OFFER_VERB_PLURAL,
    OFFER_VERB_SINGULAR,
    PLURAL_ARTICLES,
)
from server.memory.memory_change_dialogue import changed_tastes
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.memory.memory_change_dialogue import ChangedTaste
    from server.memory.recall_search import RecallHit

__all__ = ["with_changes"]

# A folded word that states a taste, in the owner's words or the diary's.
_STATES_A_TASTE: Final = re.compile(r"\b(?:gust|encant|prefier|prefer|odi|detest|soport)\w*")

type _Statement = tuple[datetime, set[str]]


def _words(text: str) -> set[str]:
    return set(normalize_spanish(text).split()) - set(ARTICLES)


def _stated_before_it_ended(taste: ChangedTaste, statements: Sequence[_Statement]) -> bool:
    words = _words(taste.value)
    return any(said < taste.ended_at and words <= body for said, body in statements)


def _clause(taste: ChangedTaste) -> str:
    plural = taste.value.split(maxsplit=1)[0].casefold() in PLURAL_ARTICLES
    verb = OFFER_VERB_PLURAL if plural else OFFER_VERB_SINGULAR
    return CHANGE_ENDED[taste.predicate].format(
        verb=verb, plural="n" if plural else "", value=taste.value
    )


async def with_changes(owner_id: int, hits: Sequence[RecallHit], answer: str) -> str:
    """Return *answer*, followed by each quoted taste the owner has changed since.

    Args:
        owner_id: The owner, already authorized to read their own ordinary memory.
        hits: The units the answer was worded from.
        answer: The recall answer.

    Returns:
        *answer* unchanged unless a unit said before a change states the changed taste.

    Raises:
        aiosqlite.Error: If the database fails; the caller must not speak the answer then.
    """
    statements = [
        (hit.unit.said_at, _words(hit.unit.body))
        for hit in hits
        if _STATES_A_TASTE.search(normalize_spanish(hit.unit.body))
    ]
    if not statements:
        return answer
    clauses = [
        _clause(taste)
        for taste in await changed_tastes(owner_id)
        if _stated_before_it_ended(taste, statements)
    ]
    if not clauses:
        return answer
    changes = " y ".join(dict.fromkeys(clauses))
    return f"{answer} {CHANGE_ENDED_NOTE.format(changes=changes)}"
