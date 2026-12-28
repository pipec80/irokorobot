"""Typed repositories for additive relational-memory v4 storage.

These repositories are intentionally isolated from legacy runtime retrieval,
prompt assembly, and authorization. A later policy-gated
plan owns any production reader or writer cutover.
"""

from __future__ import annotations

from calendar import monthrange
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from server import db
from server.cognition.clock import utc_now
from server.db import get_conn
from server.exceptions import UnstorableValueError
from server.memory.export_model import StoredRows, fetch_stored_rows
from server.memory.household_time import household_zone
from server.memory.predicate_registry import (
    PredicateCardinality,
    PredicateDefinition,
    PredicateKind,
    normalize_literal,
)
from server.timestamps import instant_text, validity_day

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    import aiosqlite


class AssertionLifecycle(StrEnum):
    """Lifecycle states stored by relational-memory v4 records."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    DISPUTED = "disputed"
    REVOKED = "revoked"
    EXPIRED = "expired"


class LiteralFactV4(BaseModel):
    """Immutable row returned after a v4 literal-fact write or lookup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    subject_entity_id: int
    predicate: str
    value_text: str
    confidence: float
    source_memory_id: int | None
    asserted_at: str
    valid_from: str | None
    valid_to: str | None
    lifecycle: AssertionLifecycle
    visibility: str
    sensitivity: str
    superseded_at: str | None
    superseded_by: int | None
    # Who confirmed the fact and when (ADR 0021): set by the one candidate writer, absent for
    # every fact that was never a candidate. Defaulted so older constructions keep working.
    confirmed_by_entity_id: int | None = None
    confirmed_at: str | None = None
    # Who asserted the fact and through which channel (migration 010, ADR 0022 decision 2):
    # NULL for every row written before it or by a writer that does not state them.
    asserted_by_entity_id: int | None = None
    channel: str | None = None
    # Set aside by the owner (Plan 0086, migration 021): no reader may say, offer or search it,
    # and clearing it brings the row back. The lifecycle stays ``active``.
    archived_at: str | None = None


class EntityRelationV4(BaseModel):
    """Immutable row returned after a v4 entity-relation write or lookup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    source_entity_id: int
    predicate: str
    target_entity_id: int
    confidence: float
    source_memory_id: int | None
    asserted_at: str
    valid_from: str | None
    valid_to: str | None
    lifecycle: AssertionLifecycle
    visibility: str
    sensitivity: str
    superseded_at: str | None
    superseded_by: int | None
    asserted_by_entity_id: int | None = None
    channel: str | None = None
    # Who confirmed the relation and when (ADR 0022 decision 2); the columns exist since
    # migration 004 and a repeat of an active triple keeps whatever the first write stored.
    confirmed_by_entity_id: int | None = None
    confirmed_at: str | None = None
    # Set aside by the owner (Plan 0086, migration 021), as on a literal fact.
    archived_at: str | None = None


type SqlValue = int | float | str | None
type SqlRow = tuple[SqlValue, ...]

_SECURITY_SENSITIVITY = "security"
_MONTH_ONLY_LENGTH = len("YYYY-MM")


def refuse_unstorable_value(
    definition: PredicateDefinition, sensitivity: str | None = None
) -> None:
    """Refuse to store a value that must not be stored (ADR 0022 decision 9, ADR 0024 decision 4).

    No writer may bypass this: it runs before any query, write or log, and the message names
    neither the value nor the subject. The predicate decides: a predicate that is not
    ``storable`` is refused whatever label the caller asks for, a ``security`` predicate keeps
    its label (nobody downgrades ``secret_holder``), and nobody labels another predicate
    ``security`` either.

    Args:
        definition: The resolved predicate whose default sensitivity applies.
        sensitivity: The caller's explicit sensitivity, if any.

    Raises:
        UnstorableValueError: If the predicate is not storable, or the caller states a
            sensitivity that is ``security`` for a predicate that is not, or is not
            ``security`` for one that is.
    """
    secret_predicate = definition.default_sensitivity == _SECURITY_SENSITIVITY
    mislabeled = (
        sensitivity is not None and (sensitivity == _SECURITY_SENSITIVITY) != secret_predicate
    )
    if not definition.storable or mislabeled:
        raise UnstorableValueError("this value cannot be stored")


def _required_int(value: SqlValue) -> int:
    """Read an integer field guaranteed by the v4 schema."""
    if isinstance(value, int):
        return value
    raise TypeError(f"expected integer SQLite value, got {type(value).__name__}")


def _required_float(value: SqlValue) -> float:
    """Read a numeric field guaranteed by the v4 schema."""
    if isinstance(value, (int, float)):
        return float(value)
    raise TypeError(f"expected numeric SQLite value, got {type(value).__name__}")


def _required_text(value: SqlValue) -> str:
    """Read a text field guaranteed by the v4 schema."""
    if isinstance(value, str):
        return value
    raise TypeError(f"expected text SQLite value, got {type(value).__name__}")


def _optional_text(value: SqlValue) -> str | None:
    """Read a nullable text field guaranteed by the v4 schema."""
    return None if value is None else _required_text(value)


def _optional_int(value: SqlValue) -> int | None:
    """Read a nullable integer field guaranteed by the v4 schema."""
    return None if value is None else _required_int(value)


async def _entity_type(entity_id: int) -> str:
    """Return an entity's persisted type or reject a missing ID."""
    conn = get_conn()
    cursor = await conn.execute("SELECT type FROM entities WHERE id = ?", (entity_id,))
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        raise ValueError(f"entity {entity_id} does not exist")
    return str(row[0])


async def _validate_literal_subject(
    subject_entity_id: int,
    definition: PredicateDefinition,
) -> None:
    """Ensure a literal definition is applied to an allowed entity type."""
    if definition.kind is not PredicateKind.LITERAL:
        raise ValueError(f"{definition.canonical_id} is not a literal predicate")
    subject_type = await _entity_type(subject_entity_id)
    if subject_type not in definition.subject_types:
        raise ValueError(f"{definition.canonical_id} does not allow subject type {subject_type}")


async def _validate_relation_endpoints(
    source_entity_id: int,
    target_entity_id: int,
    definition: PredicateDefinition,
) -> None:
    """Ensure a relation definition accepts the persisted endpoint types."""
    if definition.kind is not PredicateKind.RELATION:
        raise ValueError(f"{definition.canonical_id} is not a relation predicate")
    if source_entity_id == target_entity_id:
        raise ValueError("v4 entity relations reject a self-relation")
    source_type = await _entity_type(source_entity_id)
    target_type = await _entity_type(target_entity_id)
    if source_type not in definition.subject_types:
        raise ValueError(f"{definition.canonical_id} does not allow source type {source_type}")
    if target_type not in definition.target_types:
        raise ValueError(f"{definition.canonical_id} does not allow target type {target_type}")


def _literal_from_row(row: SqlRow) -> LiteralFactV4:
    """Convert one selected literal row to its immutable domain model."""
    return LiteralFactV4(
        id=_required_int(row[0]),
        subject_entity_id=_required_int(row[1]),
        predicate=_required_text(row[2]),
        value_text=_required_text(row[3]),
        confidence=_required_float(row[4]),
        source_memory_id=_optional_int(row[5]),
        asserted_at=_required_text(row[6]),
        valid_from=_optional_text(row[7]),
        valid_to=_optional_text(row[8]),
        lifecycle=AssertionLifecycle(_required_text(row[9])),
        visibility=_required_text(row[10]),
        sensitivity=_required_text(row[11]),
        superseded_at=_optional_text(row[12]),
        superseded_by=_optional_int(row[13]),
        confirmed_by_entity_id=_optional_int(row[14]),
        confirmed_at=_optional_text(row[15]),
        asserted_by_entity_id=_optional_int(row[16]),
        channel=_optional_text(row[17]),
        archived_at=_optional_text(row[18]),
    )


def _relation_from_row(row: SqlRow) -> EntityRelationV4:
    """Convert one selected relation row to its immutable domain model."""
    return EntityRelationV4(
        id=_required_int(row[0]),
        source_entity_id=_required_int(row[1]),
        predicate=_required_text(row[2]),
        target_entity_id=_required_int(row[3]),
        confidence=_required_float(row[4]),
        source_memory_id=_optional_int(row[5]),
        asserted_at=_required_text(row[6]),
        valid_from=_optional_text(row[7]),
        valid_to=_optional_text(row[8]),
        lifecycle=AssertionLifecycle(_required_text(row[9])),
        visibility=_required_text(row[10]),
        sensitivity=_required_text(row[11]),
        superseded_at=_optional_text(row[12]),
        superseded_by=_optional_int(row[13]),
        asserted_by_entity_id=_optional_int(row[14]),
        channel=_optional_text(row[15]),
        confirmed_by_entity_id=_optional_int(row[16]),
        confirmed_at=_optional_text(row[17]),
        archived_at=_optional_text(row[18]),
    )


_LITERAL_COLUMNS = """
    id, subject_entity_id, predicate, value_text, confidence, source_memory_id, asserted_at,
    valid_from, valid_to, lifecycle, visibility, sensitivity, superseded_at, superseded_by,
    confirmed_by_entity_id, confirmed_at, asserted_by_entity_id, channel, archived_at
"""
_RELATION_COLUMNS = """
    id, source_entity_id, predicate, target_entity_id, confidence, source_memory_id, asserted_at,
    valid_from, valid_to, lifecycle, visibility, sensitivity, superseded_at, superseded_by,
    asserted_by_entity_id, channel, confirmed_by_entity_id, confirmed_at, archived_at
"""


async def get_literal_fact(literal_fact_id: int) -> LiteralFactV4 | None:
    """Return one v4 literal fact without applying runtime authorization."""
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 WHERE id = ?",  # noqa: S608
        (literal_fact_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _literal_from_row(tuple(row)) if row is not None else None


async def get_entity_relation(relation_id: int) -> EntityRelationV4 | None:
    """Return one v4 relation without applying runtime authorization."""
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 WHERE id = ?",  # noqa: S608
        (relation_id,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return _relation_from_row(tuple(row)) if row is not None else None


async def get_active_literal_facts(
    *,
    subject_entity_id: int,
    definition: PredicateDefinition,
    include_archived: bool = False,
) -> list[LiteralFactV4]:
    """Return active facts for repository tests and future policy-gated callers.

    Args:
        subject_entity_id: The entity the facts describe.
        definition: The closed literal predicate to retrieve.
        include_archived: Also return the rows the owner set aside (Plan 0086 D-8): only the
            writers' own checks and the administration ask for them; every reader that may say,
            offer or search a fact leaves it ``False``.

    Returns:
        The active rows, by id.
    """
    if definition.kind is not PredicateKind.LITERAL:
        raise ValueError(f"{definition.canonical_id} is not a literal predicate")
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        "WHERE subject_entity_id = ? AND predicate = ? AND lifecycle = 'active' "
        f"{_unarchived(include_archived)}ORDER BY id",
        (subject_entity_id, definition.canonical_id),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_literal_from_row(tuple(row)) for row in rows]


async def get_ended_literal_facts(
    *, subject_entity_id: int, definition: PredicateDefinition, include_archived: bool = False
) -> list[LiteralFactV4]:
    """Return the history of one literal predicate: the facts corrected or revoked.

    This raw repository does not apply runtime authorization, as the active readers.

    Args:
        subject_entity_id: The entity the facts described.
        definition: The closed literal predicate to retrieve.
        include_archived: Also return the rows set aside (a deletion for good takes them).

    Returns:
        The ``superseded`` and ``revoked`` rows, by id.
    """
    if definition.kind is not PredicateKind.LITERAL:
        raise ValueError(f"{definition.canonical_id} is not a literal predicate")
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        "WHERE subject_entity_id = ? AND predicate = ? "
        f"AND lifecycle IN ('superseded', 'revoked') {_unarchived(include_archived)}ORDER BY id",
        (subject_entity_id, definition.canonical_id),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_literal_from_row(tuple(row)) for row in rows]


async def get_active_entity_relations(
    *,
    definition: PredicateDefinition,
    source_entity_id: int | None = None,
    target_entity_id: int | None = None,
    include_archived: bool = False,
) -> list[EntityRelationV4]:
    """Return active relations for repository tests and future policy-gated callers.

    This raw repository does not apply runtime authorization. Callers in the
    cognitive path must authorize before requesting relation values.

    Args:
        definition: Closed relation predicate to retrieve.
        source_entity_id: Optional source entity filter.
        target_entity_id: Optional target entity filter.
        include_archived: Also return the rows the owner set aside (Plan 0086 D-8); see
            ``get_active_literal_facts``.

    Returns:
        Active relation rows matching the supplied predicate and filters.
    """
    if definition.kind is not PredicateKind.RELATION:
        raise ValueError(f"{definition.canonical_id} is not a relation predicate")
    conn = get_conn()
    sql = (
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 "  # noqa: S608
        f"WHERE predicate = ? AND lifecycle = 'active' {_unarchived(include_archived)}"
    )
    params: tuple[object, ...] = (definition.canonical_id,)
    if source_entity_id is not None:
        sql += " AND source_entity_id = ?"
        params += (source_entity_id,)
    if target_entity_id is not None:
        sql += " AND target_entity_id = ?"
        params += (target_entity_id,)
    sql += " ORDER BY id"
    cursor = await conn.execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return [_relation_from_row(tuple(row)) for row in rows]


async def list_active_facts(
    subject_entity_id: int, *, include_archived: bool = False
) -> list[LiteralFactV4]:
    """Return every active literal fact of a subject, across predicates (Plan 0073, admin reads).

    For the local administration to show the pool; it applies no runtime authorization.

    Args:
        subject_entity_id: The entity whose active facts are listed.
        include_archived: Also list the rows the owner set aside (Plan 0086 D-8).

    Returns:
        The active rows, by id.
    """
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        f"WHERE subject_entity_id = ? AND lifecycle = 'active' {_unarchived(include_archived)}"
        "ORDER BY id",
        (subject_entity_id,),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_literal_from_row(tuple(row)) for row in rows]


async def list_card_literals(
    *, subject_entity_id: int, predicates: frozenset[str]
) -> list[LiteralFactV4]:
    """Return the subject's own rows the profile card may show (Plan 0074, ADR 0026 decision 2).

    This is the card's only door to the store. It applies no runtime authorization: the caller
    must already have evaluated, and audited, ``read_personal_conversation_memory``. It filters
    by predicate **and** by label (visibility ``personal``, sensitivity ``normal``, lifecycle
    ``active``), so a predicate added to the registry later, or a row stored under another
    label, is never served by accident.

    Args:
        subject_entity_id: The person whose rows are read.
        predicates: The allow-listed canonical predicate ids; empty returns nothing.

    Returns:
        The matching rows, newest first by ``id`` (``asserted_at`` mixes formats).
    """
    if not predicates:
        return []
    marks = ", ".join("?" for _ in predicates)
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        "WHERE subject_entity_id = ? AND lifecycle = 'active' AND visibility = 'personal' "
        f"AND sensitivity = 'normal' AND archived_at IS NULL AND predicate IN ({marks}) "
        "ORDER BY id DESC",
        (subject_entity_id, *sorted(predicates)),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_literal_from_row(tuple(row)) for row in rows]


async def list_active_relations(
    owner_entity_id: int, *, include_archived: bool = False
) -> list[EntityRelationV4]:
    """Return every active relation the owner is an endpoint of (Plan 0073, admin reads).

    Membership relations point to the owner; relative relations start from the owner. It applies
    no runtime authorization.

    Args:
        owner_entity_id: The owner whose relations are listed.
        include_archived: Also list the rows the owner set aside (Plan 0086 D-8).

    Returns:
        The active rows, by id.
    """
    conn = get_conn()
    cursor = await conn.execute(
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 "  # noqa: S608
        "WHERE (source_entity_id = ? OR target_entity_id = ?) AND lifecycle = 'active' "
        f"{_unarchived(include_archived)}ORDER BY id",
        (owner_entity_id, owner_entity_id),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [_relation_from_row(tuple(row)) for row in rows]


async def rows_about_entity(
    entity_id: int, *, include_archived: bool = False
) -> tuple[list[LiteralFactV4], list[EntityRelationV4]]:
    """The active facts about an entity and the active relations it is an endpoint of.

    For ``forget_scope`` (Plan 0086 D-7, D-13): what setting a person aside or deleting them
    reaches. It applies no runtime authorization.

    Args:
        entity_id: The person.
        include_archived: Also the rows already set aside.

    Returns:
        The facts and the relations, each by id.
    """
    archived = _unarchived(include_archived)
    cursor = await get_conn().execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        f"WHERE subject_entity_id = ? AND lifecycle = 'active' {archived}ORDER BY id",
        (entity_id,),
    )
    facts = [_literal_from_row(tuple(row)) for row in await cursor.fetchall()]
    await cursor.close()
    cursor = await get_conn().execute(
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 "  # noqa: S608
        "WHERE (source_entity_id = ? OR target_entity_id = ?) AND lifecycle = 'active' "
        f"{archived}ORDER BY id",
        (entity_id, entity_id),
    )
    relations = [_relation_from_row(tuple(row)) for row in await cursor.fetchall()]
    await cursor.close()
    return facts, relations


async def fact_texts(subject_entity_id: int) -> list[tuple[int, str]]:
    """Every literal fact of a subject, history included, as ``(id, value)`` (a deletion)."""
    cursor = await get_conn().execute(
        "SELECT id, value_text FROM literal_facts_v4 WHERE subject_entity_id = ? ORDER BY id",
        (subject_entity_id,),
    )
    rows = [(int(row[0]), str(row[1])) for row in await cursor.fetchall()]
    await cursor.close()
    return rows


async def archived_v4_rows() -> tuple[list[LiteralFactV4], list[EntityRelationV4]]:
    """Every fact and relation set aside, for ``iroko-admin archive list`` (Plan 0086 D-13)."""
    cursor = await get_conn().execute(
        f"SELECT {_LITERAL_COLUMNS} FROM literal_facts_v4 "  # noqa: S608
        "WHERE archived_at IS NOT NULL ORDER BY archived_at, id"
    )
    facts = [_literal_from_row(tuple(row)) for row in await cursor.fetchall()]
    await cursor.close()
    cursor = await get_conn().execute(
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 "  # noqa: S608
        "WHERE archived_at IS NOT NULL ORDER BY archived_at, id"
    )
    relations = [_relation_from_row(tuple(row)) for row in await cursor.fetchall()]
    await cursor.close()
    return facts, relations


_NOT_A_STORED_INSTANT = "not a stored instant"
_LEGACY_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")


def _stored_moment(text: str) -> datetime:
    """The instant of a stored timestamp: aware ISO 8601 text, or the legacy naive UTC form.

    The legacy form is exactly ``YYYY-MM-DD HH:MM:SS`` read as UTC; its producers are removed with
    the dead tables in Part B of Plan 0085. Any other text (a date alone, an hour without an
    offset, junk) is refused, and the message never carries the value.

    Raises:
        ValueError: If ``text`` is neither aware ISO 8601 nor the legacy form.
    """
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(_NOT_A_STORED_INSTANT) from None
    if moment.tzinfo is not None:
        return moment
    if _LEGACY_INSTANT.fullmatch(text) is None:
        raise ValueError(_NOT_A_STORED_INSTANT)
    return moment.replace(tzinfo=UTC)


def _opening_day(asserted: str) -> str:
    """The household day a temporal row opens on: the day of its normalised assertion instant."""
    return validity_day(_stored_moment(asserted), household_zone())


def _revocation(revoked_at: str) -> tuple[str, str]:
    """The instant a row was revoked at, and the household day its validity closes on."""
    moment = _stored_moment(revoked_at)
    return instant_text(moment), validity_day(moment, household_zone())


async def revoke_literal_fact(
    fact_id: int, *, revoked_at: str, manage_transaction: bool = True
) -> bool:
    """Revoke an active literal fact to inactive — history, never a hard delete (Plan 0073).

    The row stays with lifecycle ``revoked`` and ``valid_to`` set; the active readers stop serving
    it. Forgetting the row is CM-6.

    Args:
        fact_id: The fact to revoke.
        revoked_at: When it was revoked, as UTC ISO 8601; its household day closes the validity.
        manage_transaction: ``False`` joins the caller's open transaction.

    Returns:
        ``True`` when an active row changed, ``False`` when none did (a no-op second revoke).
    """
    instant, day = _revocation(revoked_at)
    async with _owned(manage_transaction):
        cursor = await get_conn().execute(
            "UPDATE literal_facts_v4 SET lifecycle = 'revoked', valid_to = ?, superseded_at = ? "
            "WHERE id = ? AND lifecycle = 'active'",
            (day, instant, fact_id),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed > 0


async def revoke_entity_relation(
    relation_id: int, *, revoked_at: str, manage_transaction: bool = True
) -> bool:
    """Revoke an active relation to inactive — history, never a hard delete (Plan 0073).

    Args:
        relation_id: The relation to revoke.
        revoked_at: When it was revoked, as UTC ISO 8601; its household day closes the validity.
        manage_transaction: ``False`` joins the caller's open transaction.

    Returns:
        ``True`` when an active row changed, ``False`` when none did.
    """
    instant, day = _revocation(revoked_at)
    async with _owned(manage_transaction):
        cursor = await get_conn().execute(
            "UPDATE entity_relations_v4 SET lifecycle = 'revoked', valid_to = ?, superseded_at = ? "
            "WHERE id = ? AND lifecycle = 'active'",
            (day, instant, relation_id),
        )
        changed = cursor.rowcount
        await cursor.close()
    return changed > 0


async def assert_literal_fact(
    *,
    subject_entity_id: int,
    definition: PredicateDefinition,
    value: str,
    confidence: float = 0.9,
    source_memory_id: int | None = None,
    asserted_at: str | None = None,
    visibility: str | None = None,
    sensitivity: str | None = None,
    confirmed_by_entity_id: int | None = None,
    confirmed_at: str | None = None,
    asserted_by_entity_id: int | None = None,
    channel: str | None = None,
    manage_transaction: bool = True,
) -> LiteralFactV4:
    """Persist a typed literal while applying its registry lifecycle rule.

    The function has no runtime authorization semantics. It is limited to v4
    foundation and receives a previously resolved closed-registry definition.

    ``visibility`` and ``sensitivity`` default to the registry's values, which are the
    household reader's read contract; a caller that stores something else (the candidate
    writer stores the owner's own ``personal`` data) states it explicitly and the registry
    does not move. ``confirmed_by_entity_id`` and ``confirmed_at`` record who confirmed the
    fact and when; ``asserted_by_entity_id`` and ``channel`` record who said it and through
    which channel (the canonical writer states both; older writers leave them ``None``).

    ``manage_transaction=False`` joins a transaction the caller already owns (the legacy
    migration, which commits a record with its ledger entry, and the candidate writer, which
    commits a fact with its candidate's resolution). The call then neither opens, commits
    nor rolls back, and ``db.transaction()`` is not reentrant, so the caller must not nest.

    Args:
        subject_entity_id: The entity the literal describes.
        definition: The previously resolved closed-registry predicate definition.
        value: The raw literal; normalized by the registry rule.
        confidence: Confidence in the fact, between 0 and 1.
        source_memory_id: The episodic memory it came from, if any.
        asserted_at: Assertion timestamp; now when ``None``.
        visibility: Overrides the registry's default visibility.
        sensitivity: Overrides the registry's default sensitivity.
        confirmed_by_entity_id: The entity that confirmed the fact, if any.
        confirmed_at: When it was confirmed, if it was.
        asserted_by_entity_id: The entity that asserted the fact, if stated.
        channel: The channel the assertion arrived through, if stated.
        manage_transaction: ``False`` joins the caller's open transaction.

    Returns:
        The stored literal fact.

    Raises:
        UnstorableValueError: If the effective sensitivity is ``security``; nothing
            is written or logged.
        ValueError: If the value is not a valid canonical literal or the confidence is out
            of range.
        RuntimeError: If the stored row cannot be read back.
    """
    refuse_unstorable_value(definition, sensitivity)
    await _validate_literal_subject(subject_entity_id, definition)
    normalized_value = normalize_literal(definition, value)
    if normalized_value is None:
        raise ValueError(f"{definition.canonical_id} requires a valid canonical literal")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be between 0 and 1")

    stamp = _LiteralStamp(
        visibility=visibility or definition.default_visibility,
        sensitivity=sensitivity or definition.default_sensitivity,
        confirmed_by_entity_id=confirmed_by_entity_id,
        confirmed_at=confirmed_at,
        asserted_by_entity_id=asserted_by_entity_id,
        channel=channel,
    )
    if manage_transaction:
        async with db.transaction() as conn:
            literal_fact_id = await _insert_literal_fact(
                conn,
                subject_entity_id=subject_entity_id,
                definition=definition,
                normalized_value=normalized_value,
                confidence=confidence,
                source_memory_id=source_memory_id,
                asserted_at=asserted_at,
                stamp=stamp,
            )
    else:
        # The caller owns one transaction (a legacy-migration record with its ledger entry, or
        # a candidate promotion): this call must not open, commit or roll back one of its own.
        literal_fact_id = await _insert_literal_fact(
            get_conn(),
            subject_entity_id=subject_entity_id,
            definition=definition,
            normalized_value=normalized_value,
            confidence=confidence,
            source_memory_id=source_memory_id,
            asserted_at=asserted_at,
            stamp=stamp,
        )
    result = await get_literal_fact(literal_fact_id)
    if result is None:
        raise RuntimeError("new literal fact was not readable after commit")
    return result


@dataclass(frozen=True)
class _LiteralStamp:
    """The classification, confirmation and provenance one literal is stored with."""

    visibility: str
    sensitivity: str
    confirmed_by_entity_id: int | None
    confirmed_at: str | None
    asserted_by_entity_id: int | None
    channel: str | None


async def _insert_literal_fact(
    conn: aiosqlite.Connection,
    *,
    subject_entity_id: int,
    definition: PredicateDefinition,
    normalized_value: str,
    confidence: float,
    source_memory_id: int | None,
    asserted_at: str | None,
    stamp: _LiteralStamp,
) -> int:
    """Issue the INSERT (and same-predicate supersede) on an active connection."""
    now = utc_now()
    now_text = instant_text(now)
    asserted = now_text if asserted_at is None else instant_text(_stored_moment(asserted_at))
    opening_day = _opening_day(asserted) if definition.temporal else None
    cursor = await conn.execute(
        "INSERT INTO literal_facts_v4 "
        "(subject_entity_id, predicate, value_text, confidence, source_memory_id, asserted_at, "
        "visibility, sensitivity, valid_from, confirmed_by_entity_id, confirmed_at, "
        "asserted_by_entity_id, channel) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            subject_entity_id,
            definition.canonical_id,
            normalized_value,
            confidence,
            source_memory_id,
            asserted,
            stamp.visibility,
            stamp.sensitivity,
            opening_day,
            stamp.confirmed_by_entity_id,
            stamp.confirmed_at,
            stamp.asserted_by_entity_id,
            stamp.channel,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("INSERT into literal_facts_v4 returned no lastrowid")
    literal_fact_id = int(cursor.lastrowid)
    await cursor.close()
    if definition.cardinality in {
        PredicateCardinality.SINGLE_CURRENT,
        PredicateCardinality.TEMPORAL,
    }:
        await conn.execute(
            "UPDATE literal_facts_v4 "
            "SET lifecycle = 'superseded', superseded_at = ?, "
            "superseded_by = ?, valid_to = CASE WHEN ? THEN ? ELSE valid_to END "
            "WHERE subject_entity_id = ? AND predicate = ? AND lifecycle = 'active' AND id != ?",
            (
                now_text,
                literal_fact_id,
                definition.temporal,
                # Closed on the day it was superseded (today), not on the new row's assertion
                # day: a backdated assertion must not close the old row before its own opening.
                validity_day(now, household_zone()),
                subject_entity_id,
                definition.canonical_id,
                literal_fact_id,
            ),
        )
    return literal_fact_id


async def assert_entity_relation(
    *,
    source_entity_id: int,
    target_entity_id: int,
    definition: PredicateDefinition,
    confidence: float = 0.9,
    source_memory_id: int | None = None,
    asserted_at: str | None = None,
    visibility: str | None = None,
    sensitivity: str | None = None,
    confirmed_by_entity_id: int | None = None,
    confirmed_at: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    asserted_by_entity_id: int | None = None,
    channel: str | None = None,
    manage_transaction: bool = True,
) -> EntityRelationV4:
    """Persist a typed entity relation while applying cardinality semantics.

    Mirrors ``assert_literal_fact``: ``visibility`` and ``sensitivity`` default to the
    registry's values (the household reader's read contract), ``confirmed_by_entity_id`` and
    ``confirmed_at`` record who confirmed the relation and when, and ``asserted_by_entity_id``
    and ``channel`` who said it and through which channel.

    Validity (ADR 0022 decision 6): ``valid_from`` and ``valid_to`` are ``YYYY-MM-DD`` or
    ``YYYY-MM``. A ``temporal`` predicate that arrives without ``valid_from`` begins at its
    assertion date, and the previous active relation of the same source and predicate is
    closed **at the new row's ``valid_from``**, never at the moment of the write. A row given
    an explicit ``valid_to`` is history: it is stored with lifecycle ``expired``, never closes
    the current row, may have no ``valid_from`` and cannot clash with the active-triple index.

    An exact repeat of an active triple returns the row already there **without** updating its
    classification or confirmer (a ``child_of`` made by the local setup keeps no confirmer).

    ``manage_transaction=False`` joins a transaction the caller already owns (the legacy
    migration, which commits a record with its ledger entry, and the canonical writer, which
    can commit a batch). The call then neither opens, commits nor rolls back, and
    ``db.transaction()`` is not reentrant, so the caller must not nest.

    Args:
        source_entity_id: The entity the relation starts from.
        target_entity_id: The entity it points to.
        definition: The previously resolved closed-registry predicate definition.
        confidence: Confidence in the relation, between 0 and 1.
        source_memory_id: The episodic memory it came from, if any.
        asserted_at: Assertion timestamp; now when ``None``.
        visibility: Overrides the registry's default visibility.
        sensitivity: Overrides the registry's default sensitivity.
        confirmed_by_entity_id: The entity that confirmed the relation, if any.
        confirmed_at: When it was confirmed, if it was.
        valid_from: When the relation began, as ``YYYY-MM-DD`` or ``YYYY-MM``.
        valid_to: When it ended; makes the row history.
        asserted_by_entity_id: The entity that asserted the relation, if stated.
        channel: The channel the assertion arrived through, if stated.
        manage_transaction: ``False`` joins the caller's open transaction.

    Returns:
        The stored relation, or the active one already stored for the same triple.

    Raises:
        UnstorableValueError: If the effective sensitivity is ``security``.
        ValueError: If an endpoint or the confidence is invalid, or a validity date is not a
            real ``YYYY-MM-DD`` / ``YYYY-MM`` date or ``valid_to`` precedes ``valid_from``.
        RuntimeError: If the stored row cannot be read back.
    """
    refuse_unstorable_value(definition, sensitivity)
    await _validate_relation_endpoints(source_entity_id, target_entity_id, definition)
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    _validate_validity(valid_from, valid_to)
    if definition.symmetric:
        source_entity_id, target_entity_id = sorted((source_entity_id, target_entity_id))

    stamp = _RelationStamp(
        visibility=visibility or definition.default_visibility,
        sensitivity=sensitivity or definition.default_sensitivity,
        confirmed_by_entity_id=confirmed_by_entity_id,
        confirmed_at=confirmed_at,
        valid_from=valid_from,
        valid_to=valid_to,
        asserted_by_entity_id=asserted_by_entity_id,
        channel=channel,
    )
    if manage_transaction:
        async with db.transaction() as conn:
            outcome = await _upsert_entity_relation(
                conn,
                source_entity_id=source_entity_id,
                target_entity_id=target_entity_id,
                definition=definition,
                confidence=confidence,
                source_memory_id=source_memory_id,
                asserted_at=asserted_at,
                stamp=stamp,
            )
    else:
        # The caller owns one transaction (the legacy migration with its ledger entry, or a
        # canonical-writer batch): this call must not open, commit or roll back one of its own.
        outcome = await _upsert_entity_relation(
            get_conn(),
            source_entity_id=source_entity_id,
            target_entity_id=target_entity_id,
            definition=definition,
            confidence=confidence,
            source_memory_id=source_memory_id,
            asserted_at=asserted_at,
            stamp=stamp,
        )
    if isinstance(outcome, EntityRelationV4):
        return outcome
    result = await get_entity_relation(outcome)
    if result is None:
        raise RuntimeError("new entity relation was not readable after commit")
    return result


@dataclass(frozen=True)
class _RelationStamp:
    """The classification, confirmation, provenance and validity one relation is stored with."""

    visibility: str
    sensitivity: str
    confirmed_by_entity_id: int | None
    confirmed_at: str | None
    valid_from: str | None
    valid_to: str | None
    asserted_by_entity_id: int | None
    channel: str | None


_VALIDITY_DATE = re.compile(r"[0-9]{4}-[0-9]{2}(-[0-9]{2})?")


def _validity_bound(name: str, value: str, *, end: bool) -> date:
    """Parse a ``YYYY-MM-DD`` or ``YYYY-MM`` date; a month alone is its first or last day."""
    if _VALIDITY_DATE.fullmatch(value) is None:
        raise ValueError(f"{name} must be YYYY-MM-DD or YYYY-MM")
    try:
        if len(value) == _MONTH_ONLY_LENGTH:
            first = date.fromisoformat(f"{value}-01")
            if not end:
                return first
            return first.replace(day=monthrange(first.year, first.month)[1])
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} is not a real calendar date") from exc


def _validate_validity(valid_from: str | None, valid_to: str | None) -> None:
    """Reject a validity date that is not a real ISO date, or a range that runs backwards."""
    start = _validity_bound("valid_from", valid_from, end=False) if valid_from is not None else None
    stop = _validity_bound("valid_to", valid_to, end=True) if valid_to is not None else None
    if start is not None and stop is not None and stop < start:
        raise ValueError("valid_to must not be before valid_from")


async def _upsert_entity_relation(
    conn: aiosqlite.Connection,
    *,
    source_entity_id: int,
    target_entity_id: int,
    definition: PredicateDefinition,
    confidence: float,
    source_memory_id: int | None,
    asserted_at: str | None,
    stamp: _RelationStamp,
) -> EntityRelationV4 | int:
    """Return the matching stored relation, or insert one and return its id.

    An active row (no ``valid_to``) is looked up among the active triples; a history row is
    looked up among the expired ones with the same range, so a repeat is idempotent either way.
    """
    if stamp.valid_to is None:
        lookup = "lifecycle = 'active'"
        params: tuple[object, ...] = (source_entity_id, definition.canonical_id, target_entity_id)
    else:
        lookup = "lifecycle = 'expired' AND valid_from IS ? AND valid_to = ?"
        params = (
            source_entity_id,
            definition.canonical_id,
            target_entity_id,
            stamp.valid_from,
            stamp.valid_to,
        )
    existing_cursor = await conn.execute(
        f"SELECT {_RELATION_COLUMNS} FROM entity_relations_v4 "  # noqa: S608
        f"WHERE source_entity_id = ? AND predicate = ? AND target_entity_id = ? AND {lookup}",
        params,
    )
    existing_row = await existing_cursor.fetchone()
    await existing_cursor.close()
    if existing_row is not None:
        return _relation_from_row(tuple(existing_row))

    now = utc_now()
    now_text = instant_text(now)
    asserted = now_text if asserted_at is None else instant_text(_stored_moment(asserted_at))
    valid_from = stamp.valid_from
    if valid_from is None and definition.temporal and stamp.valid_to is None:
        valid_from = _opening_day(asserted)
    cursor = await conn.execute(
        "INSERT INTO entity_relations_v4 "
        "(source_entity_id, predicate, target_entity_id, confidence, source_memory_id, "
        "asserted_at, visibility, sensitivity, valid_from, valid_to, lifecycle, "
        "confirmed_by_entity_id, confirmed_at, asserted_by_entity_id, channel) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_entity_id,
            definition.canonical_id,
            target_entity_id,
            confidence,
            source_memory_id,
            asserted,
            stamp.visibility,
            stamp.sensitivity,
            valid_from,
            stamp.valid_to,
            AssertionLifecycle.ACTIVE if stamp.valid_to is None else AssertionLifecycle.EXPIRED,
            stamp.confirmed_by_entity_id,
            stamp.confirmed_at,
            stamp.asserted_by_entity_id,
            stamp.channel,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("INSERT into entity_relations_v4 returned no lastrowid")
    relation_id = int(cursor.lastrowid)
    await cursor.close()
    if stamp.valid_to is None and definition.cardinality is PredicateCardinality.TEMPORAL:
        await _close_previous(
            conn,
            new_id=relation_id,
            source_entity_id=source_entity_id,
            predicate=definition.canonical_id,
            now_text=now_text,
        )
    return relation_id


_STORED_DAY = re.compile(r"([0-9]{4})-([0-9]{2})(?:-([0-9]{2}))?")


def _stored_day(value: str) -> date | None:
    """The calendar day of a stored validity value: a date, a month or a timestamp."""
    match = _STORED_DAY.match(value)
    if match is None:
        return None
    year, month, day = match.groups()
    try:
        return date(int(year), int(month), int(day) if day else 1)
    except ValueError:
        return None


def _closing_value(previous_from: str | None, new_from: str | None) -> str | None:
    """Where the previous relation ends: at the new ``valid_from``, never before its own start.

    A move dated before the relation it replaces cannot end that relation earlier than it began,
    so the older row is closed at its own start (a zero-length range) rather than inverted.
    """
    if previous_from is None or new_from is None:
        return new_from
    previous_day, new_day = _stored_day(previous_from), _stored_day(new_from)
    if previous_day is not None and new_day is not None and new_day < previous_day:
        return previous_from
    return new_from


async def _close_previous(
    conn: aiosqlite.Connection, *, new_id: int, source_entity_id: int, predicate: str, now_text: str
) -> None:
    """Supersede the active rows of one source and predicate, each at the new row's start."""
    cursor = await conn.execute(
        "SELECT id, valid_from FROM entity_relations_v4 "
        "WHERE source_entity_id = ? AND predicate = ? AND lifecycle = 'active' AND id != ?",
        (source_entity_id, predicate, new_id),
    )
    previous = [(int(row[0]), _optional_text(row[1])) for row in await cursor.fetchall()]
    await cursor.close()
    cursor = await conn.execute(
        "SELECT valid_from FROM entity_relations_v4 WHERE id = ?", (new_id,)
    )
    new_row = await cursor.fetchone()
    await cursor.close()
    new_from = _optional_text(new_row[0]) if new_row is not None else None
    for previous_id, previous_from in previous:
        await conn.execute(
            "UPDATE entity_relations_v4 "
            "SET lifecycle = 'superseded', superseded_at = ?, "
            "superseded_by = ?, valid_to = ? WHERE id = ?",
            (now_text, new_id, _closing_value(previous_from, new_from), previous_id),
        )


@dataclass(frozen=True)
class V4Counts:
    """How many rows the two V4 tables hold, whatever their lifecycle."""

    literals: int
    relations: int


async def count_v4_rows() -> V4Counts:
    """Count every row of the two V4 tables; a new row of either changes the count.

    The seed applier compares the counts before and after each operation to tell a write from a
    repeat (Plan 0071). The writers never delete, so a count only grows.

    Returns:
        The number of literal and relation rows.
    """
    conn = get_conn()
    counts = []
    for table in ("literal_facts_v4", "entity_relations_v4"):
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608
        row = await cursor.fetchone()
        await cursor.close()
        counts.append(0 if row is None else int(row[0]))
    return V4Counts(literals=counts[0], relations=counts[1])


_V4_TABLES = ("literal_facts_v4", "entity_relations_v4")


def _unarchived(include_archived: bool) -> str:
    """The clause that leaves out the rows the owner set aside, unless they are asked for."""
    return "" if include_archived else "AND archived_at IS NULL "


def _id_list(ids: Sequence[int]) -> tuple[str, tuple[int, ...]]:
    """The ``IN`` clause of a set of ids and its parameters (never an empty ``IN ()``)."""
    values = tuple(sorted({int(value) for value in ids}))
    return ", ".join("?" for _ in values) or "NULL", values


async def _set_archived(conn: aiosqlite.Connection, table: str, ids: Sequence[int], at: str) -> int:
    marks, values = _id_list(ids)
    cursor = await conn.execute(
        f"UPDATE {table} SET archived_at = ? "  # noqa: S608 - a table of `_V4_TABLES`
        f"WHERE id IN ({marks}) AND lifecycle = 'active' AND archived_at IS NULL "
        "AND visibility = 'personal' AND sensitivity = 'normal'",
        (at, *values),
    )
    changed = max(cursor.rowcount, 0)
    await cursor.close()
    return changed


async def archive_v4_rows(
    conn: aiosqlite.Connection,
    *,
    facts: Sequence[int],
    relations: Sequence[int],
    at: str,
) -> tuple[int, int]:
    """Set active facts and relations aside, inside the caller's transaction (Plan 0086 D-7).

    A row already archived keeps its first instant; a row that is not active is left alone.

    Args:
        conn: The connection of an open ``db.transaction()``.
        facts: The literal facts to set aside.
        relations: The relations to set aside.
        at: The archive instant (32-character UTC); one voice archive uses one instant.

    Returns:
        How many facts and how many relations were set aside.
    """
    return (
        await _set_archived(conn, "literal_facts_v4", facts, at),
        await _set_archived(conn, "entity_relations_v4", relations, at),
    )


async def restore_archived_v4(conn: aiosqlite.Connection, *, at: str) -> tuple[int, int]:
    """Bring back every fact and relation set aside at *at* (``iroko-admin archive restore``).

    Args:
        conn: The connection of an open ``db.transaction()``.
        at: The archive instant of the group to restore.

    Returns:
        How many facts and how many relations came back.
    """
    counts: list[int] = []
    for table in _V4_TABLES:
        cursor = await conn.execute(
            f"UPDATE {table} SET archived_at = NULL WHERE archived_at = ?",  # noqa: S608
            (at,),
        )
        counts.append(max(cursor.rowcount, 0))
        await cursor.close()
    return counts[0], counts[1]


async def delete_literal_fact_row(conn: aiosqlite.Connection, row_id: int) -> int:
    """Delete one literal fact for good, inside the caller's transaction (Plan 0086 D-12).

    Only ``deletion_register`` calls it, under the deletion protocol. A fact that superseded or was superseded
    by it keeps its row; the link becomes NULL.

    Returns:
        How many rows went (0 when it was already gone: a replay is idempotent).
    """
    cursor = await conn.execute("DELETE FROM literal_facts_v4 WHERE id = ?", (row_id,))
    deleted = max(cursor.rowcount, 0)
    await cursor.close()
    return deleted


async def delete_entity_relation_row(conn: aiosqlite.Connection, row_id: int) -> int:
    """Delete one relation for good, inside the caller's transaction (Plan 0086 D-12).

    Only ``deletion_register`` calls it, under the deletion protocol.

    Returns:
        How many rows went (0 when it was already gone: a replay is idempotent).
    """
    cursor = await conn.execute("DELETE FROM entity_relations_v4 WHERE id = ?", (row_id,))
    deleted = max(cursor.rowcount, 0)
    await cursor.close()
    return deleted


async def supersede_literal_fact(
    conn: aiosqlite.Connection, fact_id: int, *, by: int, at: str
) -> bool:
    """Close an active fact as history because the owner corrected it (ADR 0032 decision 4).

    Inside the caller's transaction: the row becomes ``superseded`` by *by*, its validity closes
    on the household day of *at*; it is never edited or deleted.

    Args:
        conn: The connection of an open ``db.transaction()``.
        fact_id: The fact the owner corrected.
        by: The fact that replaces it.
        at: When it was corrected (32-character UTC).

    Returns:
        Whether an active row changed.
    """
    instant, day = _revocation(at)
    cursor = await conn.execute(
        "UPDATE literal_facts_v4 SET lifecycle = 'superseded', valid_to = ?, superseded_at = ?, "
        "superseded_by = ? WHERE id = ? AND lifecycle = 'active'",
        (day, instant, by, fact_id),
    )
    changed = cursor.rowcount
    await cursor.close()
    return changed > 0


async def unarchive_literal_fact(conn: aiosqlite.Connection, fact_id: int) -> bool:
    """Bring one fact back because the owner said it again and confirmed it (Plan 0086 D-9).

    Args:
        conn: The connection of an open ``db.transaction()``.
        fact_id: The fact to bring back.

    Returns:
        Whether the fact was archived and is not any more.
    """
    cursor = await conn.execute(
        "UPDATE literal_facts_v4 SET archived_at = NULL WHERE id = ? AND archived_at IS NOT NULL",
        (fact_id,),
    )
    changed = cursor.rowcount
    await cursor.close()
    return changed > 0


def _owned(manage_transaction: bool) -> AbstractAsyncContextManager[object]:
    """Own a transaction, or join the one the caller owns (``db.transaction`` is not reentrant)."""
    return db.transaction() if manage_transaction else nullcontext()


def _channel_filter(channels: Collection[str]) -> tuple[str, tuple[str, ...]]:
    """The ``IN`` clause of a set of channels and its parameters (never an empty ``IN ()``)."""
    values = tuple(sorted(str(channel) for channel in channels))
    return ", ".join("?" for _ in values) or "NULL", values


async def count_rows_by_channel(channels: Collection[str]) -> int:
    """Count the V4 rows, literal and relation, written through any of these channels.

    Args:
        channels: The channels to count (``IMPORT_CHANNELS``, ``VOICE_CHANNELS``).

    Returns:
        The number of rows of any lifecycle; a row with no channel is never counted.
    """
    placeholders, values = _channel_filter(channels)
    total = 0
    for table in _V4_TABLES:
        cursor = await get_conn().execute(
            f"SELECT COUNT(*) FROM {table} WHERE channel IN ({placeholders})",  # noqa: S608
            values,
        )
        row = await cursor.fetchone()
        await cursor.close()
        total += 0 if row is None else int(row[0])
    return total


async def delete_rows_by_channel(
    channels: Collection[str], *, manage_transaction: bool = True
) -> int:
    """Delete every V4 row written through these channels (the retraction of an import).

    A row of another channel, or with none (the local setup, the legacy migration), is never
    touched. Plan 0071 uses it only while the robot is being commissioned and nothing was learned
    by voice (ADR 0024 decision 8).

    Args:
        channels: The channels whose rows are deleted (``IMPORT_CHANNELS``).
        manage_transaction: ``False`` joins the caller's open transaction.

    Returns:
        How many rows were deleted.
    """
    placeholders, values = _channel_filter(channels)
    deleted = 0
    async with _owned(manage_transaction):
        for table in _V4_TABLES:
            cursor = await get_conn().execute(
                f"DELETE FROM {table} WHERE channel IN ({placeholders})",  # noqa: S608
                values,
            )
            deleted += max(cursor.rowcount, 0)
            await cursor.close()
    return deleted


async def entity_has_rows(entity_id: int) -> bool:
    """Return whether any V4 row, of any lifecycle, is about the entity or points at it.

    Args:
        entity_id: The entity a cleanup would delete.

    Returns:
        ``True`` for a literal about it or a relation with it at either end.
    """
    cursor = await get_conn().execute(
        "SELECT EXISTS (SELECT 1 FROM literal_facts_v4 WHERE subject_entity_id = ?) "
        "OR EXISTS (SELECT 1 FROM entity_relations_v4 "
        "WHERE source_entity_id = ? OR target_entity_id = ?)",
        (entity_id, entity_id, entity_id),
    )
    row = await cursor.fetchone()
    await cursor.close()
    return row is not None and bool(row[0])


_FACT_EXPORT_COLUMNS = (
    "id",
    "subject_entity_id",
    "predicate",
    "value_text",
    "lifecycle",
    "sensitivity",
    "visibility",
    "valid_from",
    "valid_to",
    "asserted_at",
    "confirmed_at",
    "superseded_by",
    "superseded_at",
    "archived_at",
    "channel",
)


async def facts_for_export() -> StoredRows:
    """Every literal fact, every lifecycle and the archived ones, for an export (Plan 0087 D-5)."""
    return await fetch_stored_rows(
        _FACT_EXPORT_COLUMNS,
        f"SELECT {', '.join(_FACT_EXPORT_COLUMNS)} FROM literal_facts_v4 ORDER BY id",  # noqa: S608
    )


_RELATION_EXPORT_COLUMNS = (
    "id",
    "source_entity_id",
    "predicate",
    "target_entity_id",
    "lifecycle",
    "sensitivity",
    "visibility",
    "valid_from",
    "valid_to",
    "asserted_at",
    "confirmed_at",
    "superseded_by",
    "superseded_at",
    "archived_at",
    "channel",
)


async def relations_for_export() -> StoredRows:
    """Every relation, every lifecycle and the archived ones, for an export (Plan 0087 D-5)."""
    return await fetch_stored_rows(
        _RELATION_EXPORT_COLUMNS,
        f"SELECT {', '.join(_RELATION_EXPORT_COLUMNS)} FROM entity_relations_v4 ORDER BY id",  # noqa: S608
    )
