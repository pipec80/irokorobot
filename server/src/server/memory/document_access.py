"""Who may read a document, and the one place a document cue reads them (Plan 0088 D-15).

The order of the recall read (ADR 0028 decision 5): the face-identified speaker at ``basic``, the
``read_personal_document`` action for the speaker's own ``personal`` data, the audit row **before**
the search, then the search and the worded answer. A ``normal`` document is read as
``DataSensitivity.NORMAL``; a ``sensitive`` one as ``PRIVATE``, and only with no second face in
view: then it is left out of the request and of the search, and nothing tells the speaker that
one exists. It never raises: a failing audit or search answers «No lo encuentro en tus
documentos.». A question that asked for no document (``cue.uncued``, ADR 0044) reads ``normal`` ones
alone and answers nothing where the others say a fixed phrase. Each read logs its route, outcome and
counts; never a text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import TYPE_CHECKING, Final

from server.cognition.authorization import (
    AuthorizationRequest,
    ConsentStatus,
    DataSensitivity,
    DataVisibility,
    evaluate_authorization,
)
from server.cognition.identity_fusion import FusionReason
from server.cognition.models import AuthorizationAction, AuthorizationStatus
from server.cognition.response_plan import (
    DOCUMENT_NEWEST_UNDATED,
    NOT_IN_DOCUMENTS,
    DocumentReply,
)
from server.memory.document_answer import (
    LISTING_MAX_TITLES,
    word_document,
    word_listing,
    word_newest,
    word_outline,
    word_quotation,
)
from server.memory.document_search import (
    SourcedOutline,
    SourcedSearch,
    newest_document,
    outline_document,
    search_documents,
)
from server.memory.document_store import recent_titles
from server.memory.household_authorization import record_authorization_decision
from server.memory.profile_card_access import may_read_own_memory
from server.memory.retrieval import GATE_ID

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    import httpx

    from server.cognition.document_cues import DocumentCue
    from server.cognition.identity import ActivePersonContext
    from server.memory.candidate_policy import AuditWriter, PolicyEvaluator
    from server.memory.document_store import (
        DocumentLevel,
        DocumentListing,
        DocumentOutline,
        DocumentSearch,
    )

logger = logging.getLogger(__name__)

__all__ = ["NOT_IN_DOCUMENTS", "UNCUED_SEARCH_TIMEOUT_S", "document_reply", "readable_levels"]

#: Seconds an uncued question waits for its search before the turn converses. The embedding model
#: took 2.6 s to load on the laptop and 0.04 s once loaded (docs/evals/0096-uncued-bench.md).
UNCUED_SEARCH_TIMEOUT_S: Final = 5.0

type DocumentSearcher = Callable[..., Awaitable[DocumentSearch]]
type DocumentAnswerer = Callable[..., Awaitable[str]]
type DocumentOutliner = Callable[..., Awaitable[DocumentOutline]]
type DocumentTitles = Callable[..., Awaitable[DocumentListing]]

_NORMAL_ONLY: Final[frozenset[DocumentLevel]] = frozenset({"normal"})
_BOTH: Final[frozenset[DocumentLevel]] = frozenset({"normal", "sensitive"})


def readable_levels(faces: FusionReason | None) -> frozenset[DocumentLevel]:
    """The levels the speaker may hear: ``sensitive`` only with no second face in view."""
    return _NORMAL_ONLY if faces is FusionReason.VETO_MULTIPLE_FACES else _BOTH


def _hits(search: DocumentSearch | None) -> int:
    return 0 if search is None else len(search.hits)


def _logged(
    cue: DocumentCue,
    outcome: str,
    search: DocumentSearch | None = None,
    *,
    count: int | None = None,
) -> None:
    # A listing names documents, it finds no hits: its number is logged as a count, never as hits.
    key, number = ("count", count) if count is not None else ("hits", _hits(search))
    route = "uncued" if cue.uncued else cue.strength.value
    logger.info(
        "Document read: %s (%s, %s=%d)",
        outcome,
        route,
        key,
        number,
        extra={
            "event": "document.read",
            "route": route,
            "outcome": outcome,
            key: number,
            "rejected": 0 if search is None else search.rejected,
            "named": len(cue.named),
            "specific": len(cue.specific),
            "gate": GATE_ID,
        },
    )


def _request(
    actor: ActivePersonContext,
    person_id: int,
    levels: frozenset[DocumentLevel],
    correlation_id: UUID,
    now: datetime,
) -> AuthorizationRequest:
    sensitivity = {DataSensitivity.NORMAL}
    if "sensitive" in levels:
        sensitivity.add(DataSensitivity.PRIVATE)
    return AuthorizationRequest(
        actor=actor,
        action=AuthorizationAction.READ_PERSONAL_DOCUMENT,
        target_person_id=person_id,
        visibility=frozenset({DataVisibility.PERSONAL}),
        sensitivity=frozenset(sensitivity),
        consent=ConsentStatus.NOT_REQUIRED,
        correlation_id=correlation_id,
        requested_at=now,
    )


async def _outline_reply(
    person_id: int, cue: DocumentCue, levels: frozenset[DocumentLevel], outline: DocumentOutliner
) -> DocumentReply:
    """The outline of the named document, after the policy and the audit row (a failing read
    answers the fixed phrase; no named document is no scope, as a search that finds none)."""
    try:
        read = await outline(person_id, cue, levels=levels)
    except Exception as exc:  # a database error answers that it does not find it
        logger.warning("Document outline failed (%s)", type(exc).__name__)
        _logged(cue, "search_failed")
        return DocumentReply(text=NOT_IN_DOCUMENTS)
    if not read.scope_found:
        _logged(cue, "no_document")
        return DocumentReply(text=None, scope_found=False)
    _logged(cue, "outline")
    one = read.source_id if isinstance(read, SourcedOutline) else None
    return DocumentReply(text=word_outline(read), found=True, source_id=one)


async def _listing_reply(
    person_id: int, cue: DocumentCue, levels: frozenset[DocumentLevel], titles: DocumentTitles
) -> DocumentReply:
    """The count and newest titles of the speaker's documents, after the policy and the audit row
    (a failing read answers the fixed phrase; the log holds the outcome and the count only)."""
    try:
        read = await titles(owner_entity_id=person_id, levels=levels, limit=LISTING_MAX_TITLES)
    except Exception as exc:  # a database error answers that it does not find it
        logger.warning("Document listing failed (%s)", type(exc).__name__)
        _logged(cue, "search_failed")
        return DocumentReply(text=NOT_IN_DOCUMENTS)
    _logged(cue, "listing", count=read.count)
    return DocumentReply(text=word_listing(read), found=True)


async def _newest_reply(
    person_id: int, cue: DocumentCue, levels: frozenset[DocumentLevel]
) -> DocumentReply:
    """The title and date of the newest document of a kind, after the policy and the audit row (a
    failing read answers the fixed phrase; none of the kind is no scope)."""
    try:
        newest = await newest_document(person_id, cue, levels=levels)
    except Exception as exc:  # a database error answers that it does not find it
        logger.warning("Document newest failed (%s)", type(exc).__name__)
        _logged(cue, "search_failed")
        return DocumentReply(text=NOT_IN_DOCUMENTS)
    if not newest.held:
        _logged(cue, "no_document")
        return DocumentReply(text=None, scope_found=False)
    if newest.title is None:
        return _undated(cue)
    _logged(cue, "newest")
    return DocumentReply(
        text=word_newest(newest.title), found=True, source_id=newest.title.source_id
    )


def _undated(cue: DocumentCue) -> DocumentReply:
    """No document of the kind says its date, so none is the newest."""
    _logged(cue, "undated")
    return DocumentReply(text=DOCUMENT_NEWEST_UNDATED)


async def _uncued_reply(
    cue: DocumentCue, question: str, search: Awaitable[DocumentSearch]
) -> DocumentReply:
    """The quotation for a question that asked for no document, after the policy and the audit row;
    ``text=None`` for a failing or slow search, nothing found or no sentence to quote."""
    try:
        async with asyncio.timeout(UNCUED_SEARCH_TIMEOUT_S):
            found = await search
    except Exception as exc:  # the turn goes on as ordinary conversation
        logger.warning("Document search failed (%s)", type(exc).__name__)
        _logged(cue, "search_failed")
        return DocumentReply(text=None)
    text = word_quotation(question, found) if found.hits else None
    if text is None:
        _logged(cue, "no_sentence" if found.hits else "nothing_found", found)
        return DocumentReply(text=None)
    _logged(cue, "found", found)
    one = found.source_id if isinstance(found, SourcedSearch) else None
    return DocumentReply(text=text, found=True, source_id=one)


async def document_reply(  # noqa: PLR0911 - one logged return per outcome, as recall_reply
    actor: ActivePersonContext,
    cue: DocumentCue,
    *,
    question: str,
    faces: FusionReason | None,
    correlation_id: UUID,
    now: datetime,
    client: httpx.AsyncClient,
    search: DocumentSearcher = search_documents,
    answer: DocumentAnswerer = word_document,
    outline: DocumentOutliner = outline_document,
    titles: DocumentTitles = recent_titles,
    policy: PolicyEvaluator = evaluate_authorization,
    audit: AuditWriter = record_authorization_decision,
    source_id: int | None = None,
) -> DocumentReply:
    """Answer a document question for the speaker, after the policy and the audit row.

    Args:
        actor: The turn's speaker, resolved by the face (never spends a grant).
        cue: The document question.
        question: What the owner asked, as transcribed (only for the worded answer).
        faces: The turn's identity reason; ``VETO_MULTIPLE_FACES`` leaves ``sensitive`` out.
        correlation_id: The turn's id, so the audit row joins to the rest of the turn.
        now: The caller's clock reading (timezone-aware).
        client: Shared, lifecycle-owned HTTP client (Plan 0039).
        search: The search (``document_search.search_documents``); tests inject doubles.
        answer: The wording (``document_answer.word_document``); tests inject doubles.
        outline: The outline reader (``document_search.outline_document``) for a cue with
            ``outline`` set, read after the same policy and audit row; tests inject doubles.
        titles: The count and newest titles (``document_store.recent_titles``) for a cue with
            ``listing`` set, read after the same policy and audit row; tests inject doubles.
        policy: The pure evaluator; tests inject doubles.
        audit: The audit writer; tests inject doubles.
        source_id: Read this one source only (the follow-up slot's, Plan 0093 D-27), after the
            same policy and audit row; one not readable now is no scope.

    Returns:
        ``denied`` when the speaker was not asked or the policy refused; the fixed phrase when the
        audit or the search failed; ``scope_found=False`` when no document holds the named words;
        ``text=None`` when nothing qualified; the worded answer with ``found`` otherwise. An
        outline question answers the named document's outline (``word_outline``), with no search;
        a listing question answers the count and newest titles (``word_listing``), with none; «¿cuál
        fue mi último examen?» answers its title and date (``word_newest``), with none.
        ``source_id`` names the one document the answer came from, when there is exactly one. An
        ``uncued`` question has the quotation or ``text=None``, whatever failed.
    """
    person_id = actor.person_id
    if person_id is None or not may_read_own_memory(actor):
        _logged(cue, "not_asked")
        return DocumentReply(text=None, denied=True)
    levels = _NORMAL_ONLY if cue.uncued else readable_levels(faces)
    request = _request(actor, person_id, levels, correlation_id, now)
    decision = policy(request)
    try:
        await audit(request, decision)
    except Exception as exc:  # the audit precedes the read; a failing one means no read at all
        logger.warning("Document audit failed (%s)", type(exc).__name__)
        _logged(cue, "audit_failed")
        return DocumentReply(text=None if cue.uncued else NOT_IN_DOCUMENTS)
    if decision.decision is not AuthorizationStatus.ALLOWED:
        _logged(cue, "denied")
        return DocumentReply(text=None, denied=True)
    if cue.listing:
        return await _listing_reply(person_id, cue, levels, titles)
    if cue.outline:
        return await _outline_reply(person_id, cue, levels, outline)
    if cue.newest and not cue.query:
        return await _newest_reply(person_id, cue, levels)
    if cue.uncued:
        searching = search(person_id, cue, levels=levels, client=client, now=now)
        return await _uncued_reply(cue, question, searching)
    only = {} if source_id is None else {"only_source": source_id}
    try:
        found = await search(person_id, cue, levels=levels, client=client, now=now, **only)
    except Exception as exc:  # a database error answers that it does not find it
        logger.warning("Document search failed (%s)", type(exc).__name__)
        _logged(cue, "search_failed")
        return DocumentReply(text=NOT_IN_DOCUMENTS)
    if not found.scope_found:
        _logged(cue, "no_document", found)
        return DocumentReply(text=None, scope_found=False)
    if isinstance(found, SourcedSearch) and found.undated:
        return _undated(cue)
    one = found.source_id if isinstance(found, SourcedSearch) else None
    if not found.hits:
        _logged(cue, "nothing_found", found)
        return DocumentReply(text=None, source_id=one)
    text = await answer(client, question, found)
    _logged(cue, "found", found)
    return DocumentReply(text=text, found=True, source_id=one)
