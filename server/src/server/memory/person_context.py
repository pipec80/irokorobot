"""What the owner told about the one relative just named (Plan 0096 Task 7, ADR 0044 decision 5).

After «Tu hija se llama X.» comes one memory that names X, worded as recall words it, and one
pending topic that names X, by template. ``recall_reply`` owns the policy, the audit row, the search
and the wording; nothing here is read before it allowed the read. The filter is the name, as whole
words: a name two people carry tells nothing, and a longer name that holds this one («Ana María»
for «Ana») is another person's. Anything that fails tells nothing, so the fixed answer stands alone.
Nothing here logs a name, a memory or a topic.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import re
from typing import TYPE_CHECKING, Final

from server.cognition.recall_cues import CueStrength, RecallCue, content_words, same_relative
from server.cognition.response_plan import PERSON_PENDING
from server.memory.entity_labels import names_by_entity
from server.memory.household_time import household_day
from server.memory.pending_store import pending_topics_on, upcoming_topics
from server.memory.recall_access import recall_reply
from server.memory.recall_search import RecallSearch, search_recall
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    import httpx

    from server.cognition.identity import ActivePersonContext

logger = logging.getLogger(__name__)

__all__ = ["person_context"]

# What the search and the wording are asked, since «¿cómo se llama mi hija?» is already answered.
_ABOUT: Final = "¿Qué te conté de {about}?"
_WORD: Final = re.compile(r"\w+")
_JOINTS: Final = (" ", "-")
_PAIR: Final = 2
# What stands before the first word of a sentence, or of the whole text.
_OPENS: Final = re.compile(r"(?:^|[.!?…:])[\s¿¡«\"(]*$")
_NOTHING: Final = RecallSearch(hits=(), best_distance=None, lexical_only=False)


def _folded(text: str) -> str:
    return f" {normalize_spanish(text)} "


@dataclass
class _About:
    """The search of one relative's memories, and what it learned about their name."""

    name: str
    relative: str | None
    #: Folded names of other people that hold this name inside («ana maria» for «ana»).
    longer: tuple[str, ...] = ()
    #: Whether another person carries the same name, so no memory tells whose it is.
    shared: bool = False

    async def search(
        self, owner: int, cue: RecallCue, *, client: httpx.AsyncClient, now: datetime
    ) -> RecallSearch:
        """The best memory that names the person; with none, the best that says «mi {relative}»."""
        await self._read_names()
        if self.shared:
            return _NOTHING
        found = await search_recall(owner, cue, client=client, now=now)
        named = [hit for hit in found.hits if self.named_in(hit.unit.body)]
        if named or self.relative is None:
            return replace(found, hits=tuple(named[:1]))
        for word in same_relative(self.relative):
            found = await search_recall(owner, _cue(f"mi {word}", word), client=client, now=now)
            said = [hit for hit in found.hits if f" mi {word} " in _folded(hit.unit.body)]
            if said:
                return replace(found, hits=tuple(said[:1]))
        return _NOTHING

    async def _read_names(self) -> None:
        own = _folded(self.name)
        people = [{_folded(name) for name in names} for names in (await names_by_entity()).values()]
        self.shared = sum(own in names for names in people) > 1
        others = {name for names in people if own not in names for name in names}
        self.longer = tuple(name for name in others if own in name)

    def named_in(self, text: str) -> bool:
        """Whether *text* names the person, read as it is written.

        The name counts with its capital («la luna llena» is not Luna) and with no other name
        joined to it: «Ana María», «Ana-María» and «con María Ana» are other people, and so is a
        longer registered name. A word that only opens the sentence («Hoy Ana cantó») is no name.
        """
        words = [(m, normalize_spanish(m[0])) for m in _WORD.finditer(text)]
        folded = [word for _, word in words]
        others = {
            index for name in self.longer for at in _places(folded, name.split()) for index in at
        }
        return any(
            not others & set(at)
            and _is_capital(words[at[0]][0])
            and not _joined(text, words[at[-1]][0], words[at[-1] + 1 : at[-1] + 2])
            and not _named_before(text, [match for match, _ in words[: at[0] + 1]])
            for at in _places(folded, normalize_spanish(self.name).split())
        )


def _places(words: list[str], name: list[str]) -> list[range]:
    """Where *name* stands in *words*, as the positions of its words."""
    size = len(name)
    return [
        range(at, at + size)
        for at in range(len(words) - size + 1)
        if size and words[at : at + size] == name
    ]


def _is_capital(word: re.Match[str]) -> bool:
    return word[0][0].isupper()


def _joined(text: str, word: re.Match[str], after: list[tuple[re.Match[str], str]]) -> bool:
    """Whether another capitalised word follows *word* with only a space or a hyphen between."""
    return any(
        _is_capital(other) and text[word.end() : other.start()] in _JOINTS for other, _ in after
    )


def _named_before(text: str, words: list[re.Match[str]]) -> bool:
    """Whether a capitalised word stands right before the last of *words* and opens no sentence."""
    if len(words) < _PAIR:
        return False
    before, word = words[-_PAIR:]
    if not _is_capital(before) or text[before.end() : word.start()] not in _JOINTS:
        return False
    return not _OPENS.search(text[: before.start()])


def _cue(about: str, words: str) -> RecallCue:
    return RecallCue(
        strength=CueStrength.STRONG,
        query=_ABOUT.format(about=about),
        window=None,
        specific=frozenset(content_words(normalize_spanish(words))),
    )


async def _pending(owner: int, about: _About, *, now: datetime) -> str | None:
    """The sentence of the next pending topic that names the person, or ``None``."""
    if not pending_topics_on():
        return None
    try:
        topics = await upcoming_topics(owner, today=household_day(now))
    except Exception as exc:  # the memory found still answers without its topic
        logger.warning("Person context without topics (%s)", type(exc).__name__)
        return None
    named = next((topic for topic in topics if about.named_in(topic)), None)
    return None if named is None else PERSON_PENDING.format(topic=named.strip().rstrip("."))


async def person_context(
    actor: ActivePersonContext,
    name: str,
    relative: str | None,
    *,
    correlation_id: UUID,
    now: datetime,
    client: httpx.AsyncClient,
) -> str | None:
    """Tell what the owner told about the one relative the fixed answer named.

    Args:
        actor: The turn's speaker, resolved by the face (never spends a grant).
        name: The relative's name, as registered.
        relative: The folded word the question named them with («hija») when they are the only
            registered one, so a memory that says «mi hija» is theirs too; else ``None``.
        correlation_id: The turn's id, for the audit row.
        now: The caller's clock reading (timezone-aware).
        client: Shared, lifecycle-owned HTTP client (Plan 0039).

    Returns:
        One memory worded by recall, then «Tienes pendiente: …»; either alone; ``None`` when
        nothing names the person, the speaker may not read it or something failed. Never raises.
    """
    about = _About(name=name, relative=relative)
    cue = _cue(name, name)
    if not cue.specific:
        return None
    reply = await recall_reply(
        actor,
        cue,
        question=_ABOUT.format(about=name if relative is None else f"mi {relative} {name}"),
        correlation_id=correlation_id,
        now=now,
        client=client,
        search=about.search,
    )
    failed = reply.text is not None and not reply.found  # the fixed phrase of a failure
    if reply.denied or failed or about.shared or actor.person_id is None:
        return None
    told = [] if reply.text is None else [reply.text.strip()]
    if (pending := await _pending(actor.person_id, about, now=now)) is not None:
        told = [text if text.endswith(tuple(".!?…»")) else f"{text}." for text in told]
        told.append(pending)
    return " ".join(told) or None
