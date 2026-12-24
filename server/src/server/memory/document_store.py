"""The document store: the only SQL on the documents' tables (Plan 0088 D-8, ADR 0034 decision 4).

A source is one loaded file of one owner; its sections are its text cut under the embedding
window. Every read filters by owner and level **inside the query**, and by the sources a search
scoped, before any ranking; ``sections_by_id`` applies them again where the text is returned.
Nothing here logs a title or a text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import hashlib
import sqlite3
from typing import TYPE_CHECKING, Final, Literal, cast

import sqlite_vec

from server import db
from server.exceptions import BrainMemoryError
from server.memory.document_language import detect_language
from server.memory.document_lexical import fold_lexical
from server.memory.document_originals_owed import settle_in
from server.memory.embeddings import EMBEDDING_DIM
from server.memory.export_model import StoredRows, fetch_count, fetch_stored_rows
from server.memory.recall_store import count_rows
from server.memory.retrieval import match_expression
from server.settings import settings
from server.timestamps import day_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import aiosqlite

__all__ = [
    "LEGACY_PIPELINE_VERSION",
    "OUTLINE_LEAD_CHARS",
    "OUTLINE_MAX_ENTRIES",
    "DocumentExistsError",
    "DocumentFormat",
    "DocumentHit",
    "DocumentIndexHealth",
    "DocumentLevel",
    "DocumentListing",
    "DocumentOutline",
    "DocumentSearch",
    "DocumentSection",
    "DocumentSource",
    "NewSection",
    "NewSource",
    "OutlineEntry",
    "PipelineSource",
    "ReadableTitle",
    "SectionContext",
    "count_sections_of_another_model",
    "current_pipeline_version",
    "delete_source_row",
    "delete_sources_by_channel",
    "document_index_health",
    "insert_source",
    "mark_section_refused",
    "move_pipeline_version",
    "other_pipeline_sources",
    "outline_entries",
    "projection_counts",
    "readable_titles",
    "recent_titles",
    "section_bodies_of",
    "section_contexts",
    "section_distances_of",
    "section_lexical_hits",
    "section_vector_hits",
    "sections_around",
    "sections_by_id",
    "sections_for_export",
    "sections_to_embed_in",
    "sections_without_vector",
    "source_by_hash",
    "source_id_of",
    "sources_for_export",
    "sources_of",
    "sources_with_other_pipeline",
    "store_section_vector",
    "stored_hashes",
    "stricter",
]

type DocumentLevel = Literal["normal", "sensitive"]
type DocumentFormat = Literal[
    "md", "txt", "pdf", "camera", "docx", "xlsx", "csv", "image", "audio", "video"
]
# The write channel of a source: `admin_local`, `voice_camera`, or the alta's import channel, which
# only the import vocabulary names (an architecture guard); migration 023 checks the closed set.
type DocumentChannel = str

_PRIMARY_CODE_MASK: Final = 0xFF
# The pipeline version of every source stored before migration 025 (the column's own default).
LEGACY_PIPELINE_VERSION: Final = "legacy"
# The stages that read a document into sections and vectors, each with the version of its rules
# (ADR 0043 decision 2); the embedding model joins them from the settings. Raise a stage's number
# when its output changes: the sources read by the old one are then listed to be read again (for
# the chunker, only the formats ``document_reread._CHUNKER_FORMATS`` names).
_PIPELINE_STAGES: Final = "extractor=pages-v2;chunker=sections-v3;contextualizer=header-v1"
_SOURCE_COLUMNS: Final = "id, title, format, level, loaded_at, sections, characters, document_date"
# The sections to (re-)embed, oldest first: no vector, or a vector of another model; a section the
# configured model refused as too long (D-10) is not offered to it again.
_SECTIONS_TO_EMBED_SQL: Final = (
    "SELECT id, body FROM document_sections WHERE id IN ("
    "SELECT id FROM document_sections WHERE embedding_model IS NULL "
    "UNION ALL SELECT id FROM document_sections WHERE embedding_model < ?1 "
    "UNION ALL SELECT id FROM document_sections WHERE embedding_model > ?1) "
    "AND (vector_refused_by IS NULL OR vector_refused_by <> ?1) ORDER BY id LIMIT ?2"
)


def stricter(first: DocumentLevel, second: str) -> DocumentLevel:
    """The stricter of two levels: ``sensitive`` wins over ``normal`` (SEC-I1).

    *second* may be a stored level read from a row (a plain ``str`` the table's CHECK keeps in the set).

    The one home of the rule: a review that approves a re-read or a version takes it, and the store
    takes it again so that a replacement never weakens what it replaces.
    """
    return "sensitive" if "sensitive" in {first, second} else "normal"


def current_pipeline_version() -> str:
    """The pipeline version a source stored now carries: its stages and the embedding model.

    A change to a stage's output must bump that stage's name in ``_PIPELINE_STAGES``; nothing
    else lists the sources the old stage read.
    """
    return f"{_PIPELINE_STAGES};embedding={settings.embedding_model}"


class DocumentExistsError(BrainMemoryError):
    """The owner already has a document with the same file hash."""


@dataclass(frozen=True)
class NewSource:
    """One source to insert; its ``repr`` never shows the title.

    ``pipeline_version`` is the current one unless the caller names another (a source read by an
    older pipeline). ``document_date`` is the day the document is about, or ``None`` when the owner
    gave none (stored as ``YYYY-MM-DD``).
    """

    owner_entity_id: int
    title: str = field(repr=False)
    file_sha256: str
    format: DocumentFormat
    level: DocumentLevel
    channel: DocumentChannel
    loaded_at: str
    loaded_by_entity_id: int | None
    pipeline_version: str = field(default_factory=current_pipeline_version)
    document_date: date | None = None


@dataclass(frozen=True)
class NewSection:
    """One section to insert, at its position; its ``repr`` never shows the text.

    Attributes:
        position: Its place in the source, from 0.
        heading: Its heading path (may be empty).
        body: Its text.
        page_from: The first page it came from, or ``None`` (Markdown, text, camera).
        page_to: The last page it came from; set exactly when ``page_from`` is.
        ocr_confidence: The lowest OCR line confidence of its text (0 to 1), or ``None`` when no
            OCR read it.
        language: ``es``, ``en`` or ``pt``, or ``None`` to let the store detect it from the body
            (``detect_language``); it stays ``None`` when the body shows no language.
    """

    position: int
    heading: str = field(repr=False)
    body: str = field(repr=False)
    page_from: int | None = None
    page_to: int | None = None
    ocr_confidence: float | None = None
    language: str | None = None


@dataclass(frozen=True)
class SectionContext:
    """What names a stored section in its embedding: its source's title, heading path and page."""

    title: str = field(repr=False)
    heading: str = field(repr=False)
    page_from: int | None = None


@dataclass(frozen=True)
class DocumentSource:
    """One stored source, as ``docs list`` shows it; its ``repr`` never shows the title."""

    id: int
    title: str = field(repr=False)
    format: str
    level: str
    loaded_at: str
    sections: int
    characters: int
    document_date: date | None = None


@dataclass(frozen=True)
class DocumentSection:
    """One readable section with its source's title; its ``repr`` shows ids only."""

    id: int
    source_id: int
    position: int
    title: str = field(repr=False)
    heading: str = field(repr=False)
    body: str = field(repr=False)
    page_from: int | None = None
    page_to: int | None = None
    ocr_confidence: float | None = None
    language: str | None = None
    #: The day the section's document is about, or ``None`` (the owner gave none).
    document_date: date | None = None
    #: The stored format of its source («audio», «pdf», «md» …).
    format: str = ""


@dataclass(frozen=True)
class ReadableTitle:
    """A readable source's id, title and document date (the title step reads them together)."""

    source_id: int
    title: str = field(repr=False)
    document_date: date | None = None


@dataclass(frozen=True)
class DocumentListing:
    """What «¿qué documentos tienes?» reads: how many readable documents, the newest titles.

    Attributes:
        count: Every document the reader may hear (the titles below are only the newest).
        titles: The newest titles first; hidden from ``repr``.
    """

    count: int
    titles: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class DocumentHit:
    """One section a document search returns, with its distance when it has one."""

    section: DocumentSection
    distance: float | None


@dataclass(frozen=True)
class DocumentSearch:
    """What one document search found (Plan 0088 D-12).

    Attributes:
        scope_found: ``False`` when the cue named a document none of the readable titles holds.
        hits: At most three sections, best first.
        rejected: How many candidates the relevance gate refused.
        alike: How many readable titles hold the named words when the question picked none by a
            number or a date and more than one does (Plan 0093 D-25); else 0.
        picked: The folded words of the number or date that picked the title: not question words.
    """

    scope_found: bool
    hits: tuple[DocumentHit, ...]
    rejected: int = 0
    alike: int = 0
    picked: frozenset[str] = frozenset()


#: Characters of a section's body that an outline entry keeps (its first line is cut from them).
OUTLINE_LEAD_CHARS: Final = 200
#: Sections read for an outline at most: the answer holds a handful of topics, so a very long
#: document is never read whole for it.
OUTLINE_MAX_ENTRIES: Final = 500


@dataclass(frozen=True)
class OutlineEntry:
    """What an outline reads of one section: its heading path, the start of its body and its page.

    Its ``repr`` never shows the text.
    """

    heading: str = field(repr=False)
    lead: str = field(repr=False)
    page_from: int | None = None


@dataclass(frozen=True)
class DocumentOutline:
    """The sections of the one document an outline question names (Plan 0092 Task 14).

    Attributes:
        scope_found: ``False`` when no readable title holds the named words.
        title: The document's title.
        entries: Its sections in position order, at most ``OUTLINE_MAX_ENTRIES``.
    """

    scope_found: bool
    title: str = field(default="", repr=False)
    entries: tuple[OutlineEntry, ...] = ()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _marks(prefix: str, values: Sequence[object]) -> tuple[str, dict[str, object]]:
    """Named placeholders for an ``IN (…)`` list and their parameters."""
    names = [f"{prefix}{index}" for index in range(len(values))]
    return ", ".join(f":{name}" for name in names), dict(zip(names, values, strict=True))


async def insert_source(
    conn: aiosqlite.Connection, *, source: NewSource, sections: Sequence[NewSection]
) -> int:
    """Insert a source and its sections inside the caller's transaction.

    Args:
        conn: The connection of an open write transaction.
        source: The source.
        sections: Its sections, in order.

    Returns:
        The new source id.

    Raises:
        DocumentExistsError: If the owner already has a document with the same file hash.
    """
    try:
        cursor = await conn.execute(
            "INSERT INTO document_sources (owner_entity_id, title, file_sha256, format, level, "
            "channel, loaded_at, loaded_by_entity_id, sections, characters, pipeline_version, "
            "document_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source.owner_entity_id,
                source.title,
                source.file_sha256,
                source.format,
                source.level,
                source.channel,
                source.loaded_at,
                source.loaded_by_entity_id,
                len(sections),
                sum(len(section.body) for section in sections),
                source.pipeline_version,
                None if source.document_date is None else day_text(source.document_date),
            ),
        )
    except sqlite3.IntegrityError as exc:
        if "file_sha256" in str(exc):
            raise DocumentExistsError("The owner already has this document") from exc
        raise
    source_id = int(cursor.lastrowid or 0)
    await cursor.close()
    # A stored source holds these bytes: whatever owed the original a deletion no longer does.
    await settle_in(conn, [source.file_sha256])
    await conn.executemany(
        "INSERT INTO document_sections (source_id, position, heading, body, body_sha256, "
        "lexical_body, page_from, page_to, ocr_confidence, language) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                source_id,
                s.position,
                s.heading,
                s.body,
                _sha256(s.body),
                fold_lexical(s.body),
                s.page_from,
                s.page_to,
                s.ocr_confidence,
                s.language or detect_language(s.body),
            )
            for s in sections
        ],
    )
    return source_id


async def source_id_of(*, owner_entity_id: int, file_sha256: str) -> int | None:
    """The owner's source with this file hash, or ``None`` (the same file is never stored twice)."""
    cursor = await db.get_conn().execute(
        "SELECT id FROM document_sources WHERE owner_entity_id = ? AND file_sha256 = ?",
        (owner_entity_id, file_sha256),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return None if row is None else int(row[0])


async def stored_hashes() -> frozenset[str]:
    """Every file hash a stored source holds, whoever owns it (who keeps an original on disk)."""
    cursor = await db.get_conn().execute("SELECT DISTINCT file_sha256 FROM document_sources")
    rows = await cursor.fetchall()
    await cursor.close()
    return frozenset(str(row[0]) for row in rows)


async def source_by_hash(
    *, owner_entity_id: int, file_sha256: str
) -> tuple[int, str, DocumentLevel] | None:
    """The owner's source with this file hash, its pipeline version and level, or ``None``.

    The intake of the loading queue compares the version with ``current_pipeline_version``: equal,
    the file is a duplicate; another, it is a re-read of that source, which keeps its level.
    """
    cursor = await db.get_conn().execute(
        "SELECT id, pipeline_version, level FROM document_sources "
        "WHERE owner_entity_id = ? AND file_sha256 = ?",
        (owner_entity_id, file_sha256),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    # The column's CHECK keeps the level in the set (migration 023); ``cast`` only tells the types.
    return int(row[0]), str(row[1]), cast("DocumentLevel", str(row[2]))


async def sources_of(*, owner_entity_id: int) -> list[DocumentSource]:
    """Return the owner's sources, oldest first (``iroko-admin docs list``)."""
    cursor = await db.get_conn().execute(
        f"SELECT {_SOURCE_COLUMNS} FROM document_sources "  # noqa: S608
        "WHERE owner_entity_id = ? ORDER BY id",
        (owner_entity_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        DocumentSource(
            id=int(r[0]),
            title=str(r[1]),
            format=str(r[2]),
            level=str(r[3]),
            loaded_at=str(r[4]),
            sections=int(r[5]),
            characters=int(r[6]),
            document_date=None if r[7] is None else date.fromisoformat(str(r[7])),
        )
        for r in rows
    ]


async def readable_titles(
    *, owner_entity_id: int, levels: frozenset[DocumentLevel]
) -> list[ReadableTitle]:
    """Return the owner's sources at *levels* with their titles and dates (the title step, D-12)."""
    if not levels:
        return []
    level_marks, level_params = _marks("level", sorted(levels))
    cursor = await db.get_conn().execute(
        "SELECT id, title, document_date FROM document_sources "  # noqa: S608
        f"WHERE owner_entity_id = :owner AND level IN ({level_marks}) ORDER BY id",
        {"owner": owner_entity_id, **level_params},
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        ReadableTitle(
            int(row[0]), str(row[1]), None if row[2] is None else date.fromisoformat(str(row[2]))
        )
        for row in rows
    ]


async def recent_titles(
    *, owner_entity_id: int, levels: frozenset[DocumentLevel], limit: int
) -> DocumentListing:
    """Return how many documents the owner holds at *levels* and the newest *limit* titles.

    «¿Qué documentos tienes?» (Plan 0093 D-26): newest is the later ``loaded_at``, then the
    higher id. A level not in *levels* is neither counted nor named.
    """
    if not levels:
        return DocumentListing(count=0)
    level_marks, level_params = _marks("level", sorted(levels))
    where = f"owner_entity_id = :owner AND level IN ({level_marks})"
    params = {"owner": owner_entity_id, **level_params}
    conn = db.get_conn()
    cursor = await conn.execute(f"SELECT COUNT(*) FROM document_sources WHERE {where}", params)  # noqa: S608
    count = int((await cursor.fetchone() or (0,))[0])
    await cursor.close()
    cursor = await conn.execute(
        f"SELECT title FROM document_sources WHERE {where} "  # noqa: S608
        "ORDER BY loaded_at DESC, id DESC LIMIT :limit",
        {**params, "limit": limit},
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return DocumentListing(count=count, titles=tuple(str(row[0]) for row in rows))


def _scope(
    levels: frozenset[DocumentLevel], source_ids: Sequence[int] | None, *, level: str, source: str
) -> tuple[str, dict[str, object]]:
    """The level and source filter of a read, on the columns *level* and *source*."""
    level_marks, params = _marks("level", sorted(levels))
    clause = f"{level} IN ({level_marks})"
    if source_ids is not None:
        source_marks, source_params = _marks("source", list(source_ids))
        clause += f" AND {source} IN ({source_marks})"
        params |= source_params
    return clause, params


async def section_lexical_hits(
    *,
    owner_entity_id: int,
    terms: Sequence[str],
    levels: frozenset[DocumentLevel],
    source_ids: Sequence[int] | None,
    limit: int,
) -> list[int]:
    """Return the readable sections whose words match any term, best ``bm25`` first.

    Args:
        owner_entity_id: The owner whose sections are searched.
        terms: Content words; each is quoted, so none is read as FTS syntax.
        levels: The levels the reader may hear.
        source_ids: The scope of the title step, or ``None`` for every readable source.
        limit: How many ids at most.

    Returns:
        The section ids.
    """
    expression = match_expression(terms)
    if not expression or not levels or source_ids == []:
        return []
    scope, params = _scope(levels, source_ids, level="s.level", source="c.source_id")
    cursor = await db.get_conn().execute(
        "SELECT c.id FROM document_sections_fts f "  # noqa: S608
        "JOIN document_sections c ON c.id = f.rowid "
        "JOIN document_sources s ON s.id = c.source_id "
        f"WHERE document_sections_fts MATCH :match AND s.owner_entity_id = :owner AND {scope} "
        "ORDER BY bm25(document_sections_fts), c.id LIMIT :limit",
        {"match": expression, "owner": owner_entity_id, "limit": limit, **params},
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [int(row[0]) for row in rows]


async def section_vector_hits(
    *,
    owner_entity_id: int,
    vector: list[float],
    levels: frozenset[DocumentLevel],
    source_ids: Sequence[int] | None,
    k: int,
) -> list[tuple[int, float]]:
    """Return the nearest readable sections as ``(section id, cosine distance)``, nearest first.

    The KNN query itself filters by owner (the partition key), level and source.
    """
    if not levels or source_ids == []:
        return []
    scope, params = _scope(levels, source_ids, level="level", source="source_id")
    cursor = await db.get_conn().execute(
        "WITH knn AS (SELECT rowid AS id, distance FROM document_sections_vec "  # noqa: S608
        f"WHERE embedding MATCH :vector AND k = :k AND owner_entity_id = :owner AND {scope}) "
        "SELECT c.id, knn.distance FROM knn JOIN document_sections c ON c.id = knn.id "
        "ORDER BY knn.distance, c.id",
        {
            "vector": sqlite_vec.serialize_float32(vector),
            "k": k,
            "owner": owner_entity_id,
            **params,
        },
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [(int(row[0]), float(row[1])) for row in rows]


async def section_distances_of(
    ids: Sequence[int], vector: list[float], *, owner_entity_id: int
) -> dict[int, float]:
    """Return the cosine distance of each named section's vector (Plan 0088 D-5).

    Returns:
        ``{section id: distance}``; a section without a vector, or another owner's, is absent.
    """
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    cursor = await db.get_conn().execute(
        "SELECT rowid, vec_distance_cosine(embedding, ?) FROM document_sections_vec "  # noqa: S608
        f"WHERE owner_entity_id = ? AND rowid IN ({marks})",
        (sqlite_vec.serialize_float32(vector), owner_entity_id, *ids),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {int(row[0]): float(row[1]) for row in rows}


async def sections_by_id(
    ids: Sequence[int], *, owner_entity_id: int, levels: frozenset[DocumentLevel]
) -> list[DocumentSection]:
    """Return the sections still readable among *ids*, in the order given.

    The statement that returns the text applies the owner and level filters again, so a section
    whose source was removed after its id was found is not delivered (ADR 0031 decision 2).
    """
    if not ids or not levels:
        return []
    id_marks, id_params = _marks("id", list(ids))
    read = await _readable_sections(
        f"c.id IN ({id_marks})", id_params, owner_entity_id=owner_entity_id, levels=levels
    )
    found = {section.id: section for section in read}
    return [found[section_id] for section_id in ids if section_id in found]


async def sections_around(
    spots: Sequence[tuple[int, int]],
    reach: int,
    *,
    known: Sequence[int],
    owner_entity_id: int,
    levels: frozenset[DocumentLevel],
) -> list[DocumentSection]:
    """Return the readable sections within *reach* positions of each spot, *known* left out.

    One read, through the same owner and level filters as ``sections_by_id``; a spot only ever
    reaches the sections of its own source.

    Args:
        spots: ``(source id, position)`` pairs.
        reach: How many positions before and after each spot.
        known: Section ids already read, not read again.
        owner_entity_id: The owner whose sections are read.
        levels: The levels the reader may hear.

    Returns:
        The sections, in no particular order.
    """
    if not spots or not levels:
        return []
    ranges: list[str] = []
    params: dict[str, object] = {}
    for index, (source_id, position) in enumerate(spots):
        ranges.append(
            f"(c.source_id = :at{index} AND c.position BETWEEN :from{index} AND :to{index})"
        )
        params |= {
            f"at{index}": source_id,
            f"from{index}": position - reach,
            f"to{index}": position + reach,
        }
    known_marks, known_params = _marks("known", list(known))
    where = f"c.id NOT IN ({known_marks}) AND ({' OR '.join(ranges)})"
    return await _readable_sections(
        where, params | known_params, owner_entity_id=owner_entity_id, levels=levels
    )


async def _readable_sections(
    where: str,
    params: Mapping[str, object],
    *,
    owner_entity_id: int,
    levels: frozenset[DocumentLevel],
) -> list[DocumentSection]:
    """The sections *where* picks among the owner's at *levels*: the one statement that returns
    a section's text, so the delivery filter is written once."""
    level_marks, level_params = _marks("level", sorted(levels))
    cursor = await db.get_conn().execute(
        "SELECT c.id, c.source_id, c.position, s.title, c.heading, c.body, "  # noqa: S608
        "c.page_from, c.page_to, c.ocr_confidence, c.language, s.document_date, s.format "
        "FROM document_sections c JOIN document_sources s ON s.id = c.source_id "
        f"WHERE {where} AND s.owner_entity_id = :owner AND s.level IN ({level_marks})",
        {"owner": owner_entity_id, **params, **level_params},
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        DocumentSection(
            id=int(r[0]),
            source_id=int(r[1]),
            position=int(r[2]),
            title=str(r[3]),
            heading=str(r[4]),
            body=str(r[5]),
            page_from=None if r[6] is None else int(r[6]),
            page_to=None if r[7] is None else int(r[7]),
            ocr_confidence=None if r[8] is None else float(r[8]),
            language=None if r[9] is None else str(r[9]),
            document_date=None if r[10] is None else date.fromisoformat(str(r[10])),
            format=str(r[11]),
        )
        for r in rows
    ]


async def outline_entries(
    source_id: int, *, owner_entity_id: int, levels: frozenset[DocumentLevel]
) -> list[OutlineEntry]:
    """Return the sections of one readable source, in position order, for its outline.

    The statement applies the owner and level filters itself, so a source that is not the
    owner's or not at a readable level yields nothing (ADR 0031 decision 2). Only the heading,
    the first ``OUTLINE_LEAD_CHARS`` characters of the body and the page are read.
    """
    if not levels:
        return []
    level_marks, level_params = _marks("level", sorted(levels))
    cursor = await db.get_conn().execute(
        "SELECT c.heading, substr(c.body, 1, :lead), c.page_from "  # noqa: S608
        "FROM document_sections c JOIN document_sources s ON s.id = c.source_id "
        "WHERE c.source_id = :source AND s.owner_entity_id = :owner "
        f"AND s.level IN ({level_marks}) ORDER BY c.position LIMIT :limit",
        {
            "lead": OUTLINE_LEAD_CHARS,
            "source": source_id,
            "owner": owner_entity_id,
            "limit": OUTLINE_MAX_ENTRIES,
            **level_params,
        },
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [
        OutlineEntry(
            heading=str(r[0]), lead=str(r[1]), page_from=None if r[2] is None else int(r[2])
        )
        for r in rows
    ]


async def delete_source_row(conn: aiosqlite.Connection, source_id: int) -> int:
    """Delete one source; its sections, word rows and vectors go with it (CASCADE, triggers).

    Returns:
        How many sources were deleted (0 when it was already gone).
    """
    cursor = await conn.execute("DELETE FROM document_sources WHERE id = ?", (source_id,))
    deleted = max(cursor.rowcount, 0)
    await cursor.close()
    return deleted


async def delete_sources_by_channel(channels: frozenset[str]) -> int:
    """Delete the sources of *channels* inside the caller's transaction (the alta's ``--replace``).

    Returns:
        How many sources were deleted; their sections, word rows and vectors go with them.
    """
    marks, params = _marks("channel", sorted(channels))
    cursor = await db.get_conn().execute(
        f"DELETE FROM document_sources WHERE channel IN ({marks})",  # noqa: S608
        params,
    )
    deleted = max(cursor.rowcount, 0)
    await cursor.close()
    return deleted


async def store_section_vector(section_id: int, vector: list[float], *, model: str) -> bool:
    """Index a section's vector with its owner, level and source, in one transaction.

    Returns:
        ``False`` when the section is gone; ``True`` otherwise (an old vector is replaced).

    Raises:
        ValueError: If the vector has the wrong size.
    """
    if len(vector) != EMBEDDING_DIM:
        raise ValueError("a document vector has the wrong size")
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT s.owner_entity_id, s.level, s.id FROM document_sections c "
            "JOIN document_sources s ON s.id = c.source_id WHERE c.id = ?",
            (section_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return False
        await conn.execute("DELETE FROM document_sections_vec WHERE rowid = ?", (section_id,))
        await conn.execute(
            "INSERT INTO document_sections_vec (rowid, owner_entity_id, level, source_id, "
            "embedding) VALUES (?, ?, ?, ?, ?)",
            (
                section_id,
                int(row[0]),
                str(row[1]),
                int(row[2]),
                sqlite_vec.serialize_float32(vector),
            ),
        )
        await conn.execute(
            "UPDATE document_sections SET embedding_model = ?, vector_refused_by = NULL "
            "WHERE id = ?",
            (model, section_id),
        )
    return True


async def mark_section_refused(section_id: int, *, model: str) -> bool:
    """Record that *model* refused a section as too long (D-10); it stays searchable by words.

    Returns:
        ``False`` when the section is gone.
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE document_sections SET vector_refused_by = ?, embedding_model = NULL "
            "WHERE id = ?",
            (model, section_id),
        )
        changed = cursor.rowcount > 0
        await cursor.close()
        # A vector of the model before would keep the model guard above zero for ever.
        await conn.execute("DELETE FROM document_sections_vec WHERE rowid = ?", (section_id,))
    return changed


async def sections_without_vector(limit: int) -> list[tuple[int, str]]:
    """Return ``(id, body)`` of the oldest sections to (re-)embed with the configured model."""
    cursor = await db.get_conn().execute(_SECTIONS_TO_EMBED_SQL, (settings.embedding_model, limit))
    rows = await cursor.fetchall()
    await cursor.close()
    return [(int(row[0]), str(row[1])) for row in rows]


async def section_contexts(ids: Sequence[int]) -> dict[int, SectionContext]:
    """Return the title, heading path and page of each named section, for its embedding.

    The indexing job reads this (as ``sections_without_vector``): it embeds a section for its
    owner and returns no text to a reader.

    Returns:
        ``{section id: context}``; a section that is gone is absent.
    """
    if not ids:
        return {}
    marks, params = _marks("id", list(ids))
    cursor = await db.get_conn().execute(
        "SELECT c.id, s.title, c.heading, c.page_from FROM document_sections c "  # noqa: S608
        f"JOIN document_sources s ON s.id = c.source_id WHERE c.id IN ({marks})",
        params,
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return {
        int(r[0]): SectionContext(
            title=str(r[1]), heading=str(r[2]), page_from=None if r[3] is None else int(r[3])
        )
        for r in rows
    }


@dataclass(frozen=True)
class PipelineSource:
    """A source read by another pipeline version than the current one (Plan 0093 Task 10).

    ``file_sha256`` names its kept original; nothing here shows a title.
    """

    id: int
    version: str
    file_sha256: str
    format: str
    level: DocumentLevel


async def other_pipeline_sources() -> list[PipelineSource]:
    """Return the sources read by another pipeline version than the current one, by id.

    A change of any stage or of the embedding model lists them: they are the sources Plan 0093
    re-reads or re-embeds (``document_reread`` tells which). The backfill alone re-embeds only on a
    change of the embedding model (a section whose vector another model computed).
    """
    cursor = await db.get_conn().execute(
        "SELECT id, pipeline_version, file_sha256, format, level FROM document_sources "
        "WHERE pipeline_version <> ? ORDER BY id",
        (current_pipeline_version(),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    # The column's CHECK keeps the level in the set (migration 023); ``cast`` only tells the types.
    return [
        PipelineSource(int(r[0]), str(r[1]), str(r[2]), str(r[3]), cast("DocumentLevel", str(r[4])))
        for r in rows
    ]


async def sources_with_other_pipeline() -> list[int]:
    """Return the ids of the sources read by another pipeline version than the current one."""
    return [source.id for source in await other_pipeline_sources()]


async def move_pipeline_version(
    source_id: int,
    *,
    expected: str,
    new: str,
    clear_models: bool = False,
    unnamed_model: str | None = None,
) -> bool:
    """Set a source's pipeline version if it still holds *expected* (a compare-and-set).

    Args:
        source_id: The source.
        expected: The version it must hold now.
        new: The version to set.
        clear_models: Also forget which model embedded each of its sections (set it NULL), so the
            backfill embeds them again; their old vectors stay searchable until replaced (the
            same model, so the same space).
        unnamed_model: The model to name on its sections that name none: the one that computed the
            vectors they still hold, so the search's guard counts them as another model's.

    Returns:
        ``False`` when the source is gone or holds another version: nothing changed.
    """
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE document_sources SET pipeline_version = ? WHERE id = ? AND pipeline_version = ?",
            (new, source_id, expected),
        )
        changed = cursor.rowcount > 0
        await cursor.close()
        if changed and clear_models:
            await conn.execute(
                "UPDATE document_sections SET embedding_model = NULL WHERE source_id = ?",
                (source_id,),
            )
        if changed and unnamed_model is not None:
            await conn.execute(
                "UPDATE document_sections SET embedding_model = ? "
                "WHERE source_id = ? AND embedding_model IS NULL",
                (unnamed_model, source_id),
            )
    return changed


async def sections_to_embed_in(source_id: int) -> int:
    """Count the source's sections the backfill would still embed (the same rule as its query).

    A section is done when the configured model embedded it or refused it as too long (D-10).
    """
    return await count_rows(
        db.get_conn(),
        "SELECT COUNT(*) FROM document_sections WHERE source_id = ?1 "
        "AND (embedding_model IS NULL OR embedding_model <> ?2) "
        "AND (vector_refused_by IS NULL OR vector_refused_by <> ?2)",
        (source_id, settings.embedding_model),
    )


async def count_sections_of_another_model(owner_entity_id: int) -> int:
    """Count the owner's sections whose vector another model computed (the model guard).

    While it is above zero a vector search would compare two embedding spaces, so the document
    search goes by words only (ADR 0031 decision 8), as recall does.
    """
    return await count_rows(
        db.get_conn(),
        "SELECT COUNT(*) FROM document_sections c JOIN document_sources s ON s.id = c.source_id "
        "WHERE s.owner_entity_id = ? AND c.embedding_model IS NOT NULL "
        "AND c.embedding_model <> ?",
        (owner_entity_id, settings.embedding_model),
    )


_SOURCE_EXPORT_COLUMNS: Final = (
    "id",
    "owner_entity_id",
    "title",
    "level",
    "format",
    "channel",
    "loaded_at",
    "sections",
    "characters",
)
_SECTION_EXPORT_COLUMNS: Final = ("id", "source_id", "position", "heading", "body")


async def sources_for_export() -> StoredRows:
    """Every document source, for an export (Plan 0088 D-19)."""
    return await fetch_stored_rows(
        _SOURCE_EXPORT_COLUMNS,
        f"SELECT {', '.join(_SOURCE_EXPORT_COLUMNS)} FROM document_sources ORDER BY id",  # noqa: S608
    )


async def section_bodies_of(*, owner_entity_id: int) -> dict[int, list[str]]:
    """Return the section bodies of the owner's sources, by source id, in reading order.

    The query filters by owner: another person's rows are never fetched (the near-duplicate check
    of ``iroko-admin docs review`` compares the owner's own text only).
    """
    cursor = await db.get_conn().execute(
        "SELECT c.source_id, c.body FROM document_sections c "
        "JOIN document_sources s ON s.id = c.source_id WHERE s.owner_entity_id = ? "
        "ORDER BY c.source_id, c.position",
        (owner_entity_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    bodies: dict[int, list[str]] = {}
    for source_id, body in rows:
        bodies.setdefault(int(source_id), []).append(str(body))
    return bodies


async def sections_for_export() -> StoredRows:
    """Every section's text, never a vector, for an export (Plan 0088 D-19)."""
    return await fetch_stored_rows(
        _SECTION_EXPORT_COLUMNS,
        f"SELECT {', '.join(_SECTION_EXPORT_COLUMNS)} FROM document_sections "  # noqa: S608
        "ORDER BY source_id, position",
    )


async def projection_counts() -> tuple[int, int]:
    """How many word-index rows and vectors the sections project, for an export.

    Returns:
        The rows of ``document_sections_fts`` and of ``document_sections_vec``.
    """
    return (
        await fetch_count("SELECT count(*) FROM document_sections_fts"),
        await fetch_count("SELECT count(*) FROM document_sections_vec"),
    )


@dataclass(frozen=True)
class DocumentIndexHealth:
    """Counts about the documents' word index and vectors: ints only, no value."""

    fts_errors: int
    vectors_without_section: int
    sections_without_fts_row: int
    sections_without_vector: int
    sections_of_another_model: int
    sections_refused: int


async def _fts_errors(conn: aiosqlite.Connection) -> int:
    """FTS5 ``integrity-check`` of the section index: 0 or 1 (as ``recall_store``)."""
    try:
        await conn.execute(
            "INSERT INTO document_sections_fts (document_sections_fts, rank) "
            "VALUES ('integrity-check', 1)"
        )
    except sqlite3.DatabaseError as exc:
        if exc.sqlite_errorcode & _PRIMARY_CODE_MASK != sqlite3.SQLITE_CORRUPT:
            raise BrainMemoryError("The document text index check could not run") from exc
        return 1
    finally:
        await conn.rollback()
    return 0


async def document_index_health(conn: aiosqlite.Connection) -> DocumentIndexHealth:
    """Count what is wrong, or still pending, in the document index (``iroko-admin health``)."""
    return DocumentIndexHealth(
        fts_errors=await _fts_errors(conn),
        vectors_without_section=await count_rows(
            conn,
            "SELECT COUNT(*) FROM document_sections_vec "
            "WHERE rowid NOT IN (SELECT id FROM document_sections)",
        ),
        sections_without_fts_row=await count_rows(
            conn,
            "SELECT COUNT(*) FROM document_sections "
            "WHERE id NOT IN (SELECT id FROM document_sections_fts_docsize)",
        ),
        sections_without_vector=await count_rows(
            conn,
            "SELECT COUNT(*) FROM document_sections WHERE vector_refused_by IS NULL "
            "AND id NOT IN (SELECT rowid FROM document_sections_vec)",
        ),
        sections_of_another_model=await count_rows(
            conn,
            "SELECT COUNT(*) FROM document_sections "
            "WHERE embedding_model IS NOT NULL AND embedding_model <> ?",
            (settings.embedding_model,),
        ),
        sections_refused=await count_rows(
            conn, "SELECT COUNT(*) FROM document_sections WHERE vector_refused_by IS NOT NULL"
        ),
    )
