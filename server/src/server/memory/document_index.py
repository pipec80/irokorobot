"""Fitting the document sections to the model's window and embedding them (Plan 0088 D-10).

A section is embedded as «{título} · {ruta de encabezados} · página N» followed by its body
(Plan 0092, ADR 0043 decision 2); a part the section does not have is left out. At load, when
Ollama answers, each section's tokens are counted **with that header** and a section at the window
is cut again **before** it is inserted (its body is cut, never the header); with Ollama down the
character cap alone applies. Every section is embedded with ``truncate=False``, so none is ever
cut silently: one the model still refuses is marked (``vector_refused_by``), logged with its id
only and stays searchable by its words. Nothing here raises to its caller or logs a text.
"""

from __future__ import annotations

from dataclasses import replace
import logging
from typing import TYPE_CHECKING, Final, Literal

import httpx

from server.exceptions import LLMError
from server.llm_transport import ollama_embed, ollama_token_count
from server.memory.document_extract import DocumentRefusedError
from server.memory.document_office import CELL_SEPARATOR
from server.memory.document_sections import (
    ROW_SEPARATOR,
    TABLE_FORMATS,
    TOO_LONG,
    max_sections,
    split_body,
)
from server.memory.document_store import (
    mark_section_refused,
    section_contexts,
    sections_without_vector,
    store_section_vector,
)
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from server.memory.document_store import DocumentFormat, NewSection, SectionContext

logger = logging.getLogger(__name__)

__all__ = [
    "EMBEDDING_WINDOW_TOKENS",
    "FitPreemptedError",
    "backfill_sections",
    "embed_section",
    "fit_sections",
]

#: The window of ``granite-embedding:278m`` (``bert.context_length``, Plan 0088 audit item 6).
EMBEDDING_WINDOW_TOKENS: Final = 512
_HTTP_BAD_REQUEST: Final = 400
_HEADER_SEPARATOR: Final = " · "
_HEADER_BODY_GLUE: Final = "\n"
_PAGE_LABEL: Final = "página"
# A row of fewer cells has none to cut at: its first cell, then one more.
_MIN_CELLS_TO_CUT: Final = 3


class FitPreemptedError(Exception):
    """The idle gate closed between two embeddings: the fitting stopped and nothing was written."""


def _header(title: str, heading: str, page_from: int | None) -> str:
    """«{título} · {ruta de encabezados} · página N», without the parts that are absent."""
    page = None if page_from is None else f"{_PAGE_LABEL} {page_from}"
    return _HEADER_SEPARATOR.join(part for part in (title, heading, page) if part)


def _contextual(header: str, body: str) -> str:
    """The text the model reads of a section: its header, then its body."""
    return f"{header}{_HEADER_BODY_GLUE}{body}" if header else body


def _header_of(context: SectionContext | None) -> str:
    return "" if context is None else _header(context.title, context.heading, context.page_from)


async def _fits(client: httpx.AsyncClient, text: str) -> bool:
    """Whether the model reads *text* whole (the count is capped at the window)."""
    count = await ollama_token_count(
        client, text, model=settings.embedding_model, timeout=settings.ollama_timeout_s
    )
    return count < EMBEDDING_WINDOW_TOKENS


def _row_halves(row: str) -> list[str]:
    """A table row cut in two at a cell boundary; the second half repeats the first cell.

    A row with fewer than ``_MIN_CELLS_TO_CUT`` cells has none to cut at and stays whole.
    """
    cells = row.split(CELL_SEPARATOR)
    if len(cells) < _MIN_CELLS_TO_CUT:
        return [row]
    middle = max(2, len(cells) // 2)
    return [
        CELL_SEPARATOR.join(cells[:middle]),
        CELL_SEPARATOR.join([cells[0], *cells[middle:]]),
    ]


def _halves(body: str, *, table: bool) -> list[str]:
    """*body* cut in two: a table at a row boundary (a lone row at a cell), text by its sentences."""
    if not table:
        return split_body(body, max(1, len(body) // 2))
    rows = body.split(ROW_SEPARATOR)
    if len(rows) < 2:  # noqa: PLR2004 - a lone row is cut at its cells
        return _row_halves(body)
    middle = len(rows) // 2
    return [ROW_SEPARATOR.join(rows[:middle]), ROW_SEPARATOR.join(rows[middle:])]


async def _fitted_bodies(
    client: httpx.AsyncClient,
    body: str,
    header: str,
    *,
    table: bool,
    idle: Callable[[], bool] | None,
) -> list[str]:
    """*body*, or its halves cut again until each one fits the window with its *header*.

    Raises:
        FitPreemptedError: If *idle* says a turn began before this embedding.
    """
    if idle is not None and not idle():
        raise FitPreemptedError
    if await _fits(client, _contextual(header, body)):
        return [body]
    pieces = _halves(body, table=table)
    if len(pieces) < 2:  # noqa: PLR2004 - a body that cannot be cut further is kept as it is
        return [body]
    bodies: list[str] = []
    for piece in pieces:
        bodies += await _fitted_bodies(client, piece, header, table=table, idle=idle)
    return bodies


async def fit_sections(
    client: httpx.AsyncClient,
    sections: Sequence[NewSection],
    *,
    title: str = "",
    stored_format: DocumentFormat | None = None,
    idle: Callable[[], bool] | None = None,
) -> list[NewSection]:
    """Cut again every section the model counts at its window, before it is inserted.

    The count includes the section's header (*title*, its heading path, its page); only the body
    is cut. A table (``csv``, ``xlsx``) is cut at its row boundaries, a lone row at its cells
    (the first cell repeated), never inside a cell's figures.

    Args:
        client: Shared, lifecycle-owned HTTP client (Plan 0039).
        sections: The sections cut by characters.
        title: The source's title, which opens every section's header (never logged).
        stored_format: The source's stored format, which tells a table and checks the section
            count again; ``None`` skips both.
        idle: Asked before every embedding (the background worker passes the idle gate); ``None``
            never stops (``docs add``, which the owner waits for).

    Returns:
        The sections, renumbered from 0 and keeping their pages, OCR confidence and language; as
        given when Ollama does not answer.

    Raises:
        DocumentRefusedError: If fitting leaves more sections than the format allows.
        FitPreemptedError: If *idle* said a turn began; nothing was written.
    """
    table = stored_format in TABLE_FORMATS
    fitted: list[NewSection] = []
    try:
        for section in sections:
            header = _header(title, section.heading, section.page_from)
            fitted += [
                replace(section, body=body)
                for body in await _fitted_bodies(
                    client, section.body, header, table=table, idle=idle
                )
            ]
    except (httpx.HTTPError, LLMError) as exc:
        logger.info(
            "Document sections not counted (%s): the character cap alone applies",
            type(exc).__name__,
            extra={"event": "document.fit_skipped"},
        )
        return list(sections)
    if stored_format is not None and len(fitted) > max_sections(stored_format):
        raise DocumentRefusedError(TOO_LONG)
    return [replace(section, position=i) for i, section in enumerate(fitted)]


async def embed_section(client: httpx.AsyncClient, section_id: int, body: str) -> bool:
    """Compute and store one section's vector over its header and body, never truncated.

    Never raises.

    Args:
        client: Shared, lifecycle-owned HTTP client (Plan 0039).
        section_id: The section; its source's title, heading path and page form the header.
        body: Its text (never logged).

    Returns:
        Whether a vector was stored. A section the model refuses as too long is marked and stays
        searchable by its words.
    """
    try:
        header = _header_of((await section_contexts([section_id])).get(section_id))
    except Exception as exc:  # background boundary: a section without a vector is found by words
        _log_failure(exc, section_id)
        return False
    return await _embed(client, section_id, header, body) == "stored"


async def _embed(
    client: httpx.AsyncClient, section_id: int, header: str, body: str
) -> Literal["stored", "refused", "failed"]:
    model = settings.embedding_model
    try:
        vector = await ollama_embed(
            client,
            _contextual(header, body),
            model=model,
            timeout=settings.ollama_timeout_s,
            truncate=False,
        )
        return "stored" if await store_section_vector(section_id, vector, model=model) else "failed"
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != _HTTP_BAD_REQUEST:
            _log_failure(exc, section_id)
            return "failed"
        try:
            await mark_section_refused(section_id, model=model)
        except Exception as mark_exc:  # background boundary: it is tried again on the next tick
            _log_failure(mark_exc, section_id)
            return "failed"
        logger.warning(
            "Document section longer than the model's window: kept by its words only",
            extra={"event": "document.section_too_long", "section_id": section_id},
        )
        return "refused"
    except Exception as exc:  # background boundary: a section without a vector is found by words
        _log_failure(exc, section_id)
        return "failed"


def _log_failure(exc: Exception, section_id: int) -> None:
    # Only the class is logged: the message of a failure could carry a text.
    logger.warning(
        "Document section not embedded (%s)",
        type(exc).__name__,
        extra={"event": "document.embed_error", "section_id": section_id},
    )


async def backfill_sections(client: httpx.AsyncClient, *, limit: int = 5) -> int:
    """Embed up to *limit* sections that need a vector; stop at the first failure.

    A refused section does not stop the batch: it is marked and the next one is tried.

    Returns:
        How many vectors were stored.
    """
    stored = 0
    pending = await sections_without_vector(limit)
    contexts = await section_contexts([section_id for section_id, _ in pending])
    for section_id, body in pending:
        outcome = await _embed(client, section_id, _header_of(contexts.get(section_id)), body)
        if outcome == "failed":
            break
        stored += outcome == "stored"
    if stored:
        logger.info("Document backfill: %d vector(s) stored", stored)
    return stored
