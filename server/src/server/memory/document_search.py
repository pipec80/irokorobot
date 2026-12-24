"""The document search: first the document by its title, then its sections (Plan 0088 D-12).

The content words of the cue's «{nombre}» must all be in a readable title (folded, with or
without one final «s»); the «{tipo}» word is not required, since a real file is titled by its
name, not by its kind (Plan 0092 Task 18), unless the name holds nothing else. The sources that
hold them are the scope, and a cue that names none
(«según mis documentos») searches every readable source. Inside the scope the pipeline of recall
runs (ADR 0040 decision 1): the two rankings (FTS5 and the KNN, both filtered by owner, level and
source inside the query) → every candidate read through the delivery filter → the distance of
the ones the KNN did not rank → the gate → RRF → at most three sections. The document gate has
its own thresholds, calibrated on the document bench (D-13). When the question names no document,
follows up on none and says no specific word, a candidate of the word index in the question's
language (or with either language unknown) counts as a word hit for the gate only when it holds
two of the question's content words (the words that frame it aside), or all of them when there are
fewer (Plan 0094, F-5); when its meaning is near (under ``_ONE_WORD_MAX_DISTANCE``), one shared
content word is enough.
A recording's section, cut to a sentence or two, is judged by these word rules with what was said
around it, but it borrows the question's codes and names only when no candidate of its source says
them all itself. A question that asks for no document (``cue.uncued``, ADR 0044) must also have its
nearest section within a stricter distance, and only that document answers. Nothing here logs a text.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Final

from server.cognition.document_cues import (
    COUNT_ONLY_FRAMING_WORDS,
    DOCUMENT_TYPES,
    FRAMING_WORDS,
    number_tokens,
)
from server.cognition.document_types import EXAM_TYPE
from server.cognition.recall_cues import content_words
from server.llm_transport import ollama_embed
from server.memory.document_answer import holds_a_definition
from server.memory.document_extract import MINUTES
from server.memory.document_language import Language, detect_language
from server.memory.document_lexical import fold_lexical, unit_keys, unit_phrases
from server.memory.document_sections import AUDIO_SECTION_MAX_CHARS, SECTION_MAX_CHARS
from server.memory.document_store import (
    DocumentHit,
    DocumentOutline,
    DocumentSearch,
    DocumentSection,
    count_sections_of_another_model,
    outline_entries,
    readable_titles,
    section_distances_of,
    section_lexical_hits,
    section_vector_hits,
    sections_around,
    sections_by_id,
)
from server.memory.retrieval import (
    RRF_K,
    Gate,
    GateSignals,
    capped,
    covers,
    gate_and_fuse,
    gate_near_or_named,
)
from server.settings import settings
from server.text_keys import normalize_spanish

if TYPE_CHECKING:
    from collections.abc import Hashable, Mapping, Sequence
    from datetime import datetime

    import httpx

    from server.cognition.document_cues import DocumentCue
    from server.memory.document_store import DocumentLevel, ReadableTitle

logger = logging.getLogger(__name__)

__all__ = [
    "DOCUMENT_MAX_HITS_PER_PAGE",
    "DOCUMENT_MAX_RESULTS",
    "DOCUMENT_VECTOR_K",
    "NewestDocument",
    "SourcedOutline",
    "SourcedSearch",
    "newest_document",
    "outline_document",
    "production_document_gate",
    "search_documents",
]

#: Neighbours asked of the vector index, and sections returned at most.
DOCUMENT_VECTOR_K: Final = 20
DOCUMENT_MAX_RESULTS: Final = 3
#: Hits of one page at most (ADR 0043 decision 5): a page never fills the answer on its own.
DOCUMENT_MAX_HITS_PER_PAGE: Final = 2
_MAX_TERMS: Final = 8
#: Content words a word hit must hold when the question names no document (all of them when it
#: has fewer) and the meaning is not near (Plan 0094, F-5).
_WORD_HIT_MIN_HELD: Final = 2
#: One shared content word is enough under this distance. granite-embedding:278m, 26 invented
#: questions, 2026-12-22: 23 found (16 with two words); relevant 0.21-0.41, unrelated from 0.29.
_ONE_WORD_MAX_DISTANCE: Final = 0.36
#: Positions read on each side of a recording's section: two consecutive sections together pass
#: ``AUDIO_SECTION_MAX_CHARS``, so no more than these fit within ``SECTION_MAX_CHARS``.
_NEIGHBOUR_REACH: Final = 2 * SECTION_MAX_CHARS // AUDIO_SECTION_MAX_CHARS


@dataclass(frozen=True)
class SourcedSearch(DocumentSearch):
    """A search that also says the one source its answer came from, when there is exactly one."""

    source_id: int | None = None
    #: The question asked for the newest of a kind and none of that kind has a date.
    undated: bool = False


@dataclass(frozen=True)
class NewestDocument:
    """The newest readable document of a kind: ``held`` tells whether there is one of that kind,
    and ``title`` is ``None`` when none of them has a date."""

    held: bool
    title: ReadableTitle | None = None


@dataclass(frozen=True)
class SourcedOutline(DocumentOutline):
    """An outline that also says the source it outlined."""

    source_id: int | None = None


@dataclass(frozen=True)
class _Scope:
    owner: int
    levels: frozenset[DocumentLevel]
    sources: Sequence[int] | None
    #: The question's language, the tie-breaker among equal hits; ``None`` is no preference.
    language: Language | None = None


def _held_count(section: DocumentSection, words: Sequence[frozenset[str]]) -> int:
    """How many of *words* the section holds; a word is the set of its spellings, any one counts.

    A spelling is held as written or as its folded key, so «500 mg» in the question reaches a
    section that says «500mg», and the other way round. A spelling folds to a key of one or more
    words («500mg» to «500 mg»); a key of several words must stand together in the folded text,
    so «250 mg … 500 ml» does not hold «500mg».

    A word that the document's title holds is held too (ADR 0043 decision 5: «el audio de
    WhatsApp del taller» names a title, not a sentence): the title or the body satisfies a word,
    so a name in one title never hides the document whose body holds it.
    """
    text = f"{section.heading} {section.body}"
    folded = fold_lexical(text)
    tokens = normalize_spanish(folded).split()
    return sum(
        any(
            covers(section.title, frozenset([spelling]))
            or covers(text, frozenset([spelling]))
            or _key_stands(tokens, folded, spelling)
            for spelling in spellings
        )
        for spellings in words
    )


def _holds(section: DocumentSection, words: frozenset[str]) -> bool:
    """Whether the section holds every one of *words* (``_held_count``'s rule), so that a word
    no title and no body holds excludes the section (a wrong document finds nothing)."""
    return _held_count(section, [frozenset([word]) for word in words]) == len(words)


def _counted_words(cue: DocumentCue) -> list[frozenset[str]]:
    """The words a word hit is counted on, each with its spellings.

    The content words of the folded question, the ones that only frame it aside. A unit is one
    word however it is said, held in its long or its short form («grados celsius», «°C»). None
    when the cue names a document or follows up on one, which already scopes the search, or
    says a specific word (a code, a name), which the gate requires: one shared word is enough.
    """
    if cue.named or cue.followup or cue.specific:
        return []
    units: dict[str, set[str]] = {}
    for phrase, key in unit_phrases(cue.query):
        units.setdefault(key, {normalize_spanish(key)}).add(phrase)
    of_a_unit = {word for spellings in units.values() for s in spellings for word in s.split()}
    skipped = FRAMING_WORDS | COUNT_ONLY_FRAMING_WORDS | of_a_unit
    words = content_words(normalize_spanish(fold_lexical(cue.query)))
    return [
        *(frozenset([word]) for word in words if word not in skipped),
        *(frozenset(spellings) for spellings in units.values()),
    ]


def _another_language(section: DocumentSection, language: Language | None) -> bool:
    """Whether the section and the question are both of a known language, and not the same."""
    return None not in (section.language, language) and section.language != language


def _by_words(
    section: DocumentSection,
    counted: Sequence[frozenset[str]],
    language: Language | None,
    distance: float | None,
) -> bool:
    """Whether a section the word index found counts as a word hit for the gate.

    It does when the section is written in another language, or it holds enough of the *counted*
    words: one of them when its *distance* is known and under ``_ONE_WORD_MAX_DISTANCE``, else
    ``_WORD_HIT_MIN_HELD`` (all of them when there are fewer).
    """
    # A question's words cannot be expected in a body written in another language.
    if _another_language(section, language):
        return True
    near = distance is not None and distance < _ONE_WORD_MAX_DISTANCE
    needed = 1 if near else _WORD_HIT_MIN_HELD
    return _held_count(section, counted) >= min(needed, len(counted))


def _said_around(
    section: DocumentSection, by_place: Mapping[tuple[int, int], DocumentSection]
) -> str:
    """The section's body with those around it, growing both ways up to ``SECTION_MAX_CHARS``."""
    first = last = section.position
    length = len(section.body)
    grown = True
    while grown:
        grown = False
        for position in (first - 1, last + 1):
            near = by_place.get((section.source_id, position))
            if near is not None and length + 1 + len(near.body) <= SECTION_MAX_CHARS:
                length += 1 + len(near.body)
                first, last = min(first, position), max(last, position)
                grown = True
    return " ".join(by_place[section.source_id, p].body for p in range(first, last + 1))


async def _as_judged(
    sections: Sequence[DocumentSection], scope: _Scope
) -> dict[int, DocumentSection]:
    """Each section, by id, as the word rules read it.

    A voice note is cut into sections of a sentence or two (Plan 0094 F-17), so the words of one
    question fall in several. A recording's section is judged with what was said around it in its
    own source, about what one section held before. Only the judging sees it: the hit, and what
    may be quoted, stay the section itself.
    """
    judged = {section.id: section for section in sections}
    spoken = [section for section in sections if section.format in MINUTES]
    if not spoken:
        return judged
    around = await sections_around(
        [(section.source_id, section.position) for section in spoken],
        _NEIGHBOUR_REACH,
        known=list(judged),
        owner_entity_id=scope.owner,
        levels=scope.levels,
    )
    by_place = {(s.source_id, s.position): s for s in [*sections, *around]}
    for section in spoken:
        judged[section.id] = replace(section, body=_said_around(section, by_place))
    return judged


def _key_stands(tokens: list[str], folded: str, word: str) -> bool:
    """Whether the key of *word* is in the folded text, together when it has several words."""
    key = fold_lexical(word).split()
    if len(key) == 1:
        return covers(folded, frozenset(key))
    return any(tokens[start : start + len(key)] == key for start in range(len(tokens)))


def _terms(query: str) -> tuple[str, ...]:
    """The words the index is asked for: the question folded, its unit keys, then as written.

    The stored text is folded («diez minutos» is «10 min»), so the folded question and the keys
    of its long unit words reach it; the question as written still reaches what is not folded
    (a heading, or a unit word with no number). The index query is an ``OR``, so more terms
    only add candidates, which the gate then judges.
    """
    together = " ".join([fold_lexical(query), *unit_keys(query), query])
    return content_words(together)[:_MAX_TERMS]


def production_document_gate() -> Gate:
    """ADR 0040's rule with the document thresholds (``DOCUMENT_MAX_DISTANCE``,
    ``DOCUMENT_WORD_MAX_DISTANCE``), read at call time."""
    return gate_near_or_named(
        vector=settings.document_max_distance, words=settings.document_word_max_distance
    )


def _title_words(cue: DocumentCue) -> frozenset[str]:
    """The named words a title must hold: the name's, the type words left out.

    «¿Qué temas trae el informe de epicrisis posta?» finds the file titled «epicrisis posta».
    A name made only of type words («el informe de la receta») keeps them all.
    """
    named = frozenset(cue.named)
    if cue.named_number is not None:
        named = (named - number_tokens(cue.named_number)) or named
    return (named - frozenset(DOCUMENT_TYPES)) or named


def _holding(titles: Sequence[ReadableTitle], cue: DocumentCue) -> list[ReadableTitle]:
    """The titles that hold the named words. «Examen» is asked for first, for it tells «Examen de
    sangre» from «Donación de sangre»; with no title holding it, the other words are the name."""
    named = _title_words(cue)
    asked = [named | {EXAM_TYPE}, named] if EXAM_TYPE in cue.named else [named]
    found = ([title for title in titles if covers(title.title, words)] for words in asked)
    return next((holding for holding in found if holding), [])


@dataclass(frozen=True)
class _Titles:
    """The readable titles that hold the named words, and those the number or date picks."""

    holding: list[ReadableTitle]
    picked: list[ReadableTitle]


def _picks(title: ReadableTitle, cue: DocumentCue) -> bool:
    """Whether the cue's number (as a token of the title) and date pick this title."""
    if cue.named_number is not None:
        tokens = set(normalize_spanish(title.title).split())
        if not number_tokens(cue.named_number) & tokens:
            return False
    return cue.named_date is None or cue.named_date.picks(title.document_date, title.title)


async def _title_step(owner: int, cue: DocumentCue, levels: frozenset[DocumentLevel]) -> _Titles:
    """The readable sources whose title holds the named words (the type's aside), then the ones
    the number or the date the question said picks (Plan 0093 D-25; the one step of both reads)."""
    holding = _holding(await readable_titles(owner_entity_id=owner, levels=levels), cue)
    return _Titles(holding, [title for title in holding if _picks(title, cue)])


async def newest_document(
    owner_entity_id: int, cue: DocumentCue, *, levels: frozenset[DocumentLevel]
) -> NewestDocument:
    """Read which readable document of a kind is the newest (Plan 0096, ADR 0044 decision 4).

    Args:
        owner_entity_id: The owner whose titles are read (already authorized).
        cue: The ``newest`` question; a title must hold every one of its ``named`` words, the
            type included, since the kind is all the question says.
        levels: The levels the speaker may hear (``document_access.readable_levels``).

    Returns:
        The title of the greatest document date (the last loaded among equals); a document with
        no date never wins.

    Raises:
        aiosqlite.Error: If the database fails; the caller answers that it does not find it.
    """
    readable = await readable_titles(owner_entity_id=owner_entity_id, levels=levels)
    of_the_kind = [t for t in readable if covers(t.title, frozenset(cue.named))]
    dated = [(t.document_date, t.source_id, t) for t in of_the_kind if t.document_date is not None]
    newest = max(dated, key=lambda each: each[:2])[2] if dated else None
    return NewestDocument(held=bool(of_the_kind), title=newest)


async def outline_document(
    owner_entity_id: int, cue: DocumentCue, *, levels: frozenset[DocumentLevel]
) -> DocumentOutline:
    """Read the sections of the one document an outline question names (Plan 0092 Task 14).

    The same title step as ``search_documents`` under the same owner and level filters; no
    ranking and no embedding, since an outline question has nothing to rank by. When several
    readable titles hold the named words, the one with the fewest words is outlined (the exact
    «Manual de la lavadora» before «Manual de la lavadora Samsung 2019»), then the oldest.

    Args:
        owner_entity_id: The owner whose documents are read (already authorized).
        cue: The outline question; its ``named`` words find the document by its title.
        levels: The levels the speaker may hear (``document_access.readable_levels``).

    Returns:
        ``scope_found=False`` when no readable title holds the named words; else the title and
        the sections in position order (``document_store.OUTLINE_MAX_ENTRIES`` at most).

    Raises:
        aiosqlite.Error: If the database fails; the caller answers that it does not find it.
    """
    step = await _title_step(owner_entity_id, cue, levels)
    if not step.holding:
        return DocumentOutline(scope_found=False)
    if not step.picked:
        return DocumentOutline(scope_found=True)
    _, source_id, title = min(
        (len(normalize_spanish(t.title).split()), t.source_id, t.title) for t in step.picked
    )
    entries = await outline_entries(source_id, owner_entity_id=owner_entity_id, levels=levels)
    return SourcedOutline(
        scope_found=True, title=title, entries=tuple(entries), source_id=source_id
    )


def _page_key(pair: tuple[DocumentSection, float | None]) -> Hashable:
    """What the per-page cap counts by: a section's source and page; a section with no page (a
    text document, a camera photo) is alone in its key, so it is never capped."""
    section = pair[0]
    if section.page_from is None:
        return (section.source_id, None, section.id)
    return (section.source_id, section.page_from)


async def _vector_side(
    client: httpx.AsyncClient, query: str, scope: _Scope
) -> tuple[list[float], list[tuple[int, float]]] | None:
    """The question's embedding and the KNN ranking, or ``None`` when words alone search."""
    if await count_sections_of_another_model(scope.owner):
        logger.warning(
            "document.vector off reason=model_changed", extra={"event": "document.vector_off"}
        )
        return None
    try:
        vector = await ollama_embed(
            client, query, model=settings.embedding_model, timeout=settings.ollama_timeout_s
        )
    except Exception as exc:  # degradation boundary: the words still search (as recall)
        logger.warning("Document search by words only (%s)", type(exc).__name__)
        return None
    ranked = await section_vector_hits(
        owner_entity_id=scope.owner,
        vector=vector,
        levels=scope.levels,
        source_ids=scope.sources,
        k=DOCUMENT_VECTOR_K,
    )
    return vector, ranked


def _language_first_among_ties(
    order: list[int],
    lexical: Sequence[int],
    vector: Sequence[int],
    signals: Mapping[int, GateSignals],
    gate: Gate,
    languages: Mapping[int, str | None],
    wanted: Language,
) -> list[int]:
    """Reorder *order* so that, among hits of the same fused score, the *wanted* language leads.

    The score is the Reciprocal Rank Fusion one, rebuilt from the two qualifying rankings that
    ``gate_and_fuse`` yields on their own; a hit never moves past one of a better score, and none
    is dropped. Equal scores of the same language keep the fusion's own tie rule (higher id).
    """
    score: defaultdict[int, float] = defaultdict(float)
    for ranking in (
        gate_and_fuse(lexical, [], signals, gate)[0],
        gate_and_fuse([], vector, signals, gate)[0],
    ):
        for rank, section_id in enumerate(ranking, start=1):
            # The same arithmetic as ``retrieval.rrf``, whose scores are not returned.
            score[section_id] += 1.0 / (RRF_K + rank)
    return sorted(order, key=lambda i: (-score[i], languages[i] != wanted, -i))


async def _gated(
    cue: DocumentCue,
    lexical: Sequence[int],
    side: tuple[list[float], list[tuple[int, float]]] | None,
    scope: _Scope,
    gate: Gate,
) -> tuple[list[tuple[DocumentSection, float | None]], int]:
    """Read every candidate, measure the missing distances, gate and fuse (D-5)."""
    ranked = [] if side is None else side[1]
    distances = dict(ranked)
    candidates = list(dict.fromkeys([*lexical, *distances]))
    sections = await sections_by_id(candidates, owner_entity_id=scope.owner, levels=scope.levels)
    unmeasured = [s.id for s in sections if s.id not in distances]
    if side is not None and unmeasured:
        distances |= await section_distances_of(unmeasured, side[0], owner_entity_id=scope.owner)
    words = set(lexical)
    counted = _counted_words(cue)
    judged = await _as_judged(sections, scope)
    # A source with a section that says every code or name itself lends none of them around.
    named_alone = {s.source_id for s in sections if _holds(s, cue.specific)}
    signals = {
        s.id: GateSignals(
            distance=distances.get(s.id),
            by_words=s.id in words
            and _by_words(judged[s.id], counted, scope.language, distances.get(s.id)),
            covers_specific=_holds(s if s.source_id in named_alone else judged[s.id], cue.specific),
            has_specific=bool(cue.specific),
        )
        for s in sections
    }
    order, rejected = gate_and_fuse(
        lexical, [section_id for section_id, _ in ranked], signals, gate
    )
    if scope.language is not None:
        order = _language_first_among_ties(
            order,
            lexical,
            [section_id for section_id, _ in ranked],
            signals,
            gate,
            {s.id: s.language for s in sections},
            scope.language,
        )
    by_id = {s.id: s for s in sections}
    return [(by_id[section_id], distances.get(section_id)) for section_id in order], rejected


def _definitions_first(
    term: tuple[str, ...] | None, qualified: list[tuple[DocumentSection, float | None]]
) -> list[tuple[DocumentSection, float | None]]:
    """For a definition question, the qualified sections that define its term before the others,
    so the cut to ``DOCUMENT_MAX_RESULTS`` keeps them (Plan 0094); else the order as it is."""
    if term is None:
        return qualified
    return sorted(qualified, key=lambda pair: not holds_a_definition(pair[0].body, term))


def _one_source(scope: Sequence[int] | None, answered: Sequence[int]) -> int | None:
    """The one source the answer came from: that of its hits, else the single one in scope."""
    if len(set(answered)) == 1:
        return answered[0]
    return scope[0] if not answered and scope is not None and len(scope) == 1 else None


def _of_the_nearest(
    qualified: list[tuple[DocumentSection, float | None]],
) -> list[tuple[DocumentSection, float | None]]:
    """What may answer a question that asked for no document: the sections of the document with the
    nearest one, when its known distance is within ``DOCUMENT_UNCUED_MAX_DISTANCE`` (ADR 0044
    decision 1). Another document, first by its words or its definition, never answers for it."""
    known = [(distance, s.source_id) for s, distance in qualified if distance is not None]
    distance, source = min(known, default=(None, None))
    if distance is None or distance > settings.document_uncued_max_distance:
        return []
    return [pair for pair in qualified if pair[0].source_id == source]


async def search_documents(
    owner_entity_id: int,
    cue: DocumentCue,
    *,
    levels: frozenset[DocumentLevel],
    client: httpx.AsyncClient,
    now: datetime,
    gate: Gate | None = None,
    title_step: bool = True,
    only_source: int | None = None,
) -> DocumentSearch:
    """Search the owner's readable documents for a document question.

    Args:
        owner_entity_id: The owner whose documents are searched (already authorized).
        cue: The document question.
        levels: The levels the speaker may hear (``document_access.readable_levels``).
        client: Shared, lifecycle-owned HTTP client (Plan 0039), for the question's embedding.
        now: The current time; documents do not expire, so it is unused today.
        gate: The relevance gate; ``None`` is the production rule with the document thresholds.
            The document bench passes candidate rules here, so it measures the real pipeline.
        title_step: ``False`` searches every readable source whatever the cue names (the bench
            measures the title step's gain).
        only_source: Read this one source and no other (the follow-up of Plan 0093 D-27): the
            title step is skipped, and a source that is not the owner's or not readable at
            *levels* now (deleted, replaced, ``sensitive`` with a second face) is no scope.

    Returns:
        ``scope_found=False`` when the cue names a document none of the titles holds; ``undated``
        when it asks for the newest of a kind and none of that kind has a date; else at
        most three qualifying sections, best first, and how many candidates the gate refused. An
        ``uncued`` cue finds only the document of the nearest section, within a stricter distance.

    Raises:
        aiosqlite.Error: If the database fails; the caller answers that it does not find it.
    """
    del now  # documents do not expire; kept so both searches share their signature
    sources: list[int] | None = None
    alike = 0
    if only_source is not None:
        readable = await readable_titles(owner_entity_id=owner_entity_id, levels=levels)
        if all(title.source_id != only_source for title in readable):
            return DocumentSearch(scope_found=False, hits=())
        sources = [only_source]
    elif cue.newest:
        newest = await newest_document(owner_entity_id, cue, levels=levels)
        if newest.title is None:
            return SourcedSearch(scope_found=newest.held, hits=(), undated=newest.held)
        sources = [newest.title.source_id]
    elif title_step and cue.named:
        step = await _title_step(owner_entity_id, cue, levels)
        if not step.holding:
            return DocumentSearch(scope_found=False, hits=())
        if (
            not step.picked
        ):  # the name is held but the number or date is not: nothing, never another
            return DocumentSearch(scope_found=True, hits=(), picked=cue.picked)
        sources = [title.source_id for title in step.picked]
        if cue.named_number is None and cue.named_date is None and len(sources) > 1:
            alike = len(sources)
    scope = _Scope(
        owner=owner_entity_id,
        levels=levels,
        sources=sources,
        language=detect_language(cue.query),
    )
    terms = _terms(cue.query)
    lexical = await section_lexical_hits(
        owner_entity_id=owner_entity_id,
        terms=terms,
        levels=levels,
        source_ids=sources,
        limit=DOCUMENT_VECTOR_K,
    )
    side = await _vector_side(client, cue.query, scope)
    qualified, rejected = await _gated(
        cue, lexical, side, scope, production_document_gate() if gate is None else gate
    )
    if cue.uncued:
        candidates = len(qualified)
        qualified = _of_the_nearest(qualified)
        rejected += candidates - len(qualified)
    kept = capped(
        _definitions_first(cue.term, qualified),
        key=_page_key,
        total=DOCUMENT_MAX_RESULTS,
        per_key=DOCUMENT_MAX_HITS_PER_PAGE,
    )
    return SourcedSearch(
        scope_found=True,
        hits=tuple(DocumentHit(section=section, distance=distance) for section, distance in kept),
        rejected=rejected,
        alike=alike,
        picked=cue.picked,
        source_id=_one_source(sources, [section.source_id for section, _ in kept]),
    )
