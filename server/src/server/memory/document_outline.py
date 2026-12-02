"""The deterministic outline of a document, for «¿qué temas trae el manual de la lavadora?»
(Plan 0092 Task 14, ADR 0043 decision 5).

**No model is called.** The outline is the document's headings in order, each heading path's last
heading once; a scan with no headings gives each page's first line with its page; a text with
neither gives each section's first line. It holds at most ``MAX_OUTLINE_CHARS`` characters: when
the list is cut the last topic is followed by «y más». Like a quoted sentence, an outline is read
aloud only when no line of it gives an order or holds a code: the title and every topic that
would be spoken are judged alone and joined (as spoken, by a space and by a line break), and a
single flagged line refuses the whole outline (``NOT_IN_DOCUMENTS``), never a partial one. A topic
cut away by the limit is not spoken and so is not judged. Pure: no I/O, nothing logged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from server.cognition.response_plan import (
    DOCUMENT_OUTLINE,
    DOCUMENT_OUTLINE_AND,
    DOCUMENT_OUTLINE_MORE,
    DOCUMENT_OUTLINE_PAGE,
    NOT_IN_DOCUMENTS,
)
from server.memory.document_answer import gives_an_order
from server.memory.document_secrets import flags_secret

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.memory.document_store import DocumentOutline, OutlineEntry

__all__ = ["MAX_OUTLINE_CHARS", "word_outline"]

#: Characters of the whole answer at most (about fifteen seconds of speech).
MAX_OUTLINE_CHARS: Final = 220
_MAX_TITLE_CHARS: Final = 80
_MAX_TOPIC_CHARS: Final = 60
_ELLIPSIS: Final = "…"
_TRAILING: Final = " .,;:"
_SENTENCE_STOP: Final = ".!?…"
# What joins the headings of a path in the store (``document_sections``).
_PATH_JOIN: Final = " > "
# The two joins a code or an order can hide behind: a space, and a line break.
_GLUES: Final = (" ", "\n")


def _shorten(text: str, limit: int) -> str:
    """*text* with whitespace collapsed, closing marks trimmed, cut on a word within *limit*."""
    flat = " ".join(text.split()).rstrip(_TRAILING)
    if len(flat) <= limit:
        return flat
    room = flat[: limit - len(_ELLIPSIS)]
    cut = room.rsplit(" ", 1)[0] if " " in room else room
    return f"{cut.rstrip(_TRAILING)}{_ELLIPSIS}"


def _headings(entries: Sequence[OutlineEntry]) -> list[str]:
    """The last heading of each entry's path, in order, empty ones left out."""
    return [
        topic
        for entry in entries
        if (topic := _shorten(entry.heading.rsplit(_PATH_JOIN, 1)[-1], _MAX_TOPIC_CHARS))
    ]


def _first_lines(entries: Sequence[OutlineEntry]) -> list[str]:
    """The first line of each page (a section with no page: of its own), a page's once."""
    pages: set[int] = set()
    lines: list[str] = []
    for entry in entries:
        first = next((line for line in entry.lead.splitlines() if line.strip()), "")
        if not (line := _shorten(first, _MAX_TOPIC_CHARS)):
            continue
        if entry.page_from is not None:
            if entry.page_from in pages:
                continue
            pages.add(entry.page_from)
            line = DOCUMENT_OUTLINE_PAGE.format(line=line, number=entry.page_from)
        lines.append(line)
    return lines


def _listed(topics: Sequence[str], *, more: bool) -> str:
    """«A, B y C», or «A, B, C y más» when the list is cut."""
    if more:
        return f"{', '.join(topics)} {DOCUMENT_OUTLINE_MORE}"
    if len(topics) == 1:
        return topics[0]
    return f"{', '.join(topics[:-1])} {DOCUMENT_OUTLINE_AND} {topics[-1]}"


def _sentence(title: str, topics: Sequence[str], *, more: bool) -> str:
    text = DOCUMENT_OUTLINE.format(title=title, topics=_listed(topics, more=more))
    return text if text.endswith(tuple(_SENTENCE_STOP)) else f"{text}."


def _fitting(title: str, topics: Sequence[str]) -> list[str]:
    """The first topics whose sentence stays within ``MAX_OUTLINE_CHARS`` («y más» counted)."""
    chosen: list[str] = []
    for index, topic in enumerate(topics):
        more = index + 1 < len(topics)
        if len(_sentence(title, [*chosen, topic], more=more)) > MAX_OUTLINE_CHARS:
            break
        chosen.append(topic)
    return chosen


def _refused(title: str, chosen: Sequence[str], sentence: str) -> bool:
    """Whether the title, a topic, or the pieces read together hold a code or give an order."""
    pieces = [title, *chosen]
    texts = [*pieces, sentence, *(glue.join(pieces) for glue in _GLUES)]
    return any(flags_secret(text) or gives_an_order(text) for text in texts)


def word_outline(outline: DocumentOutline) -> str:
    """The spoken outline of a document: its headings, or the first line of each page.

    Args:
        outline: The named document's title and sections, in order.

    Returns:
        «Estos son los temas de {título}: A, B y C.» within ``MAX_OUTLINE_CHARS`` characters, with
        «y más» when the list was cut; ``NOT_IN_DOCUMENTS`` when the document has nothing to
        list, or when its title or any topic that would be spoken gives an order or holds a code.
    """
    title = _shorten(outline.title, _MAX_TITLE_CHARS)
    topics = list(dict.fromkeys(_headings(outline.entries) or _first_lines(outline.entries)))
    chosen = _fitting(title, topics)
    if not chosen:
        return NOT_IN_DOCUMENTS
    sentence = _sentence(title, chosen, more=len(chosen) < len(topics))
    return NOT_IN_DOCUMENTS if _refused(title, chosen, sentence) else sentence
