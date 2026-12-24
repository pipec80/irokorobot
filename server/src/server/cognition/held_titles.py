"""A question that names a held document title with no cue (Plan 0093 D-28).

A question that holds every content word of a title the speaker may hear is a weak document cue for
that title. Pure: the caller reads the titles the speaker may hear; nothing here logs a title.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from server.cognition.definition_cues import defined_term
from server.cognition.document_cues import DOCUMENT_TYPES, DocumentCue
from server.cognition.document_types import EXAM_TYPE
from server.cognition.recall_cues import CueStrength, content_words, specific_words
from server.memory.retrieval import covers
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["held_title_cue"]

# «Examen» is a type only for the closed cues: «¿cómo estudio para el examen de química?» asks for no
# document, and «sangre» alone does not name «Examen de sangre» (Plan 0096 review).
_TYPES: Final = frozenset(DOCUMENT_TYPES) - {EXAM_TYPE}
# The verbs that say a question is about a document's content (folded).
_DOCUMENT_VERBS: Final = frozenset(
    {"dice", "decia", "trae", "trata", "contiene", "aparece", "sale", "pone"}
    | {"dicen", "decian", "traen", "tratan", "contienen", "aparecen", "salen", "ponen"}
)
# What frames a question and is no part of what it looks for (folded; the stop words are gone).
_FRAMING: Final = _TYPES | _DOCUMENT_VERBS | {"acerca", "favor", "dime"}


def _distinct_words(title: str) -> tuple[str, ...]:
    """The content words of *title* without the type words (all of them if only types remain)."""
    words = content_words(normalize_spanish(title))
    return tuple(word for word in words if word not in _TYPES) or words


def _matches(title: str, question: str, asked: frozenset[str]) -> int:
    """How many words of *title* the question holds, or 0 when it is no match (ruling 5)."""
    distinct = _distinct_words(title)
    if not distinct or not covers(question, frozenset(distinct)):
        return 0
    # The title's own type word is no sign of a document: «¿qué receta me recomiendas?» converses
    # with a file titled «Receta», as «¿cómo va el taller?» with one titled «taller».
    signs = _DOCUMENT_VERBS | (_TYPES - frozenset(distinct))
    if len(distinct) == 1 and not asked & signs:
        return 0
    return len(distinct)


def held_title_cue(message: str, titles: Sequence[str]) -> DocumentCue | None:
    """Return the weak document cue of a question that names a held title, or ``None``.

    The caller has checked that the message is a question and that the speaker may hear *titles*.
    A title matches when the question holds every content word of it, type words left out; a title
    of one such word also needs a document verb or a type word in the question. The longest
    match wins; titles of the same words are told apart later by the alike rule of the search.

    Args:
        message: Raw transcript in Spanish.
        titles: The titles the speaker may hear (the caller's readable ones).

    Returns:
        A cue naming the winning title, with what is left of the question as its query; an
        outline cue when nothing is left; ``None`` when no title matches.
    """
    question = normalize_spanish(message)
    asked = frozenset(question.split())
    scored = [(_matches(title, question, asked), len(title), title) for title in titles]
    score, _, best = max(scored, default=(0, 0, ""))
    if score == 0:
        return None
    named = content_words(normalize_spanish(best))
    stems = {word.removesuffix("s") for word in named}
    left = [
        word
        for word in content_words(question)
        if word not in _FRAMING and word.removesuffix("s") not in stems
    ]
    query = " ".join(left)
    return DocumentCue(
        strength=CueStrength.WEAK,
        named=named,
        query=query,
        specific=frozenset(
            word for word in specific_words(message) if word.removesuffix("s") not in stems
        )
        if query
        else frozenset(),
        outline=not query,
        term=defined_term(message),
    )
