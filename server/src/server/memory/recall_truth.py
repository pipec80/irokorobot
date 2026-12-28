"""Say when a quoted taste is no longer so (ADR 0032 decision 4, Plan 0097).

The diary is never edited, so «¿qué te dije que me gusta?» quoted a corrected taste as current.
The recall answer is followed by the change, read from the owner's own ordinary taste history
under the audit row of that recall. It is said only of a taste the answer says and a memory
states as the owner's own, at most one. Nothing here logs a value.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from server.memory.lexicon import (
    ARTICLES,
    CHANGE_ENDED,
    CHANGE_ENDED_NOTE,
    DIARY_PREFERENCE_FORMS,
    OFFER_VERB_PLURAL,
    OFFER_VERB_SINGULAR,
    PLURAL_ARTICLES,
    PREFERENCE_TRIGGERS,
)
from server.memory.memory_change_dialogue import changed_tastes
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.memory.memory_change_dialogue import ChangedTaste
    from server.memory.recall_search import RecallHit

__all__ = ["with_changes"]

_CLAUSE_BREAK: Final = re.compile(r"[.!?;,:\n]+")
_DENIED: Final = r"(?<!\bno )(?<!\bnunca )(?<!\btampoco )\b"
_INTENSIFIERS: Final = r"(?: (?:mucho|muchisimo|tambien|bastante))*"
# The words before the diary's form when it is the owner's taste («a su hija le gusta» is not);
# the articles are already dropped.
_DIARY_LEAD: Final = (
    r"^(?:persona (?:conto|dijo|comento) )?(?:que )?(?:(?:y|pero|tambien|ademas) )*(?:a persona )?"
)
_ALREADY_SAID: Final = " ya no "
#: Letters two forms of a word share: «canario» is carried by «canarios».
_WORD_STEM: Final = 4


def _bare(text: str) -> list[str]:
    """The folded words of *text* without the articles."""
    return [word for word in normalize_spanish(text).split() if word not in ARTICLES]


def _taste_forms(predicate: str, *, diary: bool) -> str:
    """How the owner, or the diary about the owner, states a taste of *predicate*."""
    forms = [
        DIARY_PREFERENCE_FORMS[trigger] if diary else trigger
        for trigger, taste in PREFERENCE_TRIGGERS.items()
        if taste == predicate
    ]
    lead = _DIARY_LEAD if diary else ""
    return f"{lead}{_DENIED}(?:{'|'.join(forms)}){_INTENSIFIERS}"


def _states(hit: RecallHit, predicate: str, value: str = "") -> bool:
    """Whether one clause of the memory says the owner's own taste, for *value* if given."""
    forms = _taste_forms(predicate, diary=hit.unit.kind == "episode")
    wanted = f" {re.escape(' '.join(_bare(value)))}" if value else ""
    stated = re.compile(f"{forms}{wanted}\\b")
    return any(
        stated.search(" ".join(_bare(clause))) for clause in _CLAUSE_BREAK.split(hit.unit.body)
    )


def _says(answer: str, taste: ChangedTaste) -> bool:
    """Whether the answer says the value, in this or another form of its words."""
    said = {word[:_WORD_STEM] for word in _bare(answer)}
    return {word[:_WORD_STEM] for word in _bare(taste.value)} <= said


def _clause(taste: ChangedTaste) -> str:
    plural = taste.value.split(maxsplit=1)[0].casefold() in PLURAL_ARTICLES
    verb = OFFER_VERB_PLURAL if plural else OFFER_VERB_SINGULAR
    return CHANGE_ENDED[taste.predicate].format(
        verb=verb, plural="n" if plural else "", value=taste.value
    )


async def with_changes(owner_id: int, hits: Sequence[RecallHit], answer: str) -> str:
    """Return *answer*, followed by the latest change to a taste it quotes.

    Args:
        owner_id: The owner, already authorized to read their own ordinary memory.
        hits: The units the answer may speak.
        answer: The recall answer.

    Returns:
        *answer* unchanged when it already says «ya no», or unless it says a changed taste that
        a unit said before the change states.

    Raises:
        aiosqlite.Error: If the database fails; the caller must not speak the answer then.
    """
    states_a_taste = any(_states(hit, predicate) for hit in hits for predicate in CHANGE_ENDED)
    if not states_a_taste or _ALREADY_SAID in f" {normalize_spanish(answer)} ":
        return answer
    changed = [
        taste
        for taste in await changed_tastes(owner_id)
        if _says(answer, taste)
        and any(
            hit.unit.said_at < taste.ended_at and _states(hit, taste.predicate, taste.value)
            for hit in hits
        )
    ]
    if not changed:
        return answer
    latest = max(changed, key=lambda taste: taste.ended_at)
    return f"{answer} {CHANGE_ENDED_NOTE.format(changes=_clause(latest))}"
