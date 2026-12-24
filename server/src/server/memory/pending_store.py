"""The pending-topics store: the only SQL on ``pending_topics`` (Plan 0084 D-14, a guard).

A row is what the owner said they would do on one day. It is written ``unnamed`` inside the
capture's transaction, named (or deleted) by the conversation job, read by the follow-up, marked
``asked`` once and deleted two days after its due day or with its record. Days are local household
ISO dates; instants are fixed-width UTC ISO strings. Nothing here logs a text, a topic or a day.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Literal, cast

from server import db
from server.cognition.pending_topics import follow_up_due_days
from server.cognition.spoken_dates import DayWindow, window_utc_bounds
from server.memory.candidates import iso_utc
from server.memory.export_model import StoredRows, fetch_stored_rows
from server.memory.household_time import household_day, household_zone
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    import aiosqlite

__all__ = [
    "PendingSensitivity",
    "PendingTopic",
    "archive_topics",
    "archived_topics",
    "asked_today",
    "count_naming_failure",
    "count_unlinked_topics",
    "delete_expired",
    "delete_topic_row",
    "drop",
    "due_topic",
    "insert_unnamed",
    "mark_asked",
    "next_unnamed",
    "pending_topics_on",
    "restore_archived_topics",
    "set_topic",
    "topic_texts",
    "topics_for_export",
    "upcoming_topics",
]

type PendingSensitivity = Literal["normal", "medical"]


@dataclass(frozen=True)
class PendingTopic:
    """A named open topic a greeting may pick up.

    Attributes:
        id: The row id.
        topic: The topic as named; hidden from ``repr``, it carries the owner's words.
        due_day: The local day the plan named.
        sensitivity: ``normal`` or ``medical``.
    """

    id: int
    topic: str = field(repr=False)
    due_day: date = field(repr=False)
    sensitivity: PendingSensitivity


def pending_topics_on() -> bool:
    """Whether pending topics are kept and picked up (D-1).

    The one place the three switches meet: ``PENDING_TOPICS_ENABLED`` works only with
    ``MEMORY_ENABLED`` and ``CONVERSATION_RECORD_ENABLED``; every consumer asks here.
    """
    return (
        settings.memory_enabled
        and settings.conversation_record_enabled
        and settings.pending_topics_enabled
    )


async def insert_unnamed(
    conn: aiosqlite.Connection,
    *,
    owner_entity_id: int,
    record_id: int,
    correlation_id: UUID,
    said_day: date,
    due_day: date,
    heard: str,
    sensitivity: PendingSensitivity,
    now: datetime,
    turn_id: int | None = None,
) -> int:
    """Write one unnamed topic, inside the caller's open transaction (the capture's append).

    Args:
        conn: The connection of an open ``db.transaction()``.
        owner_entity_id: The owner who said it.
        record_id: The record the turn was appended to.
        correlation_id: The turn's id; one topic per turn.
        said_day: The local day the words were said.
        due_day: The local day the plan names.
        heard: The owner's words, kept until the topic is named.
        sensitivity: ``normal`` or ``medical``.
        now: The creation instant.
        turn_id: The stored turn the topic comes from, so deleting the turn deletes the topic;
            ``None`` only for a topic whose turn is not stored.

    Returns:
        The new row's id.
    """
    cursor = await conn.execute(
        "INSERT INTO pending_topics (owner_entity_id, source_record_id, source_turn_id, "
        "correlation_id, said_day, due_day, heard, state, sensitivity, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'unnamed', ?, ?)",
        (
            owner_entity_id,
            record_id,
            turn_id,
            str(correlation_id),
            said_day.isoformat(),
            due_day.isoformat(),
            heard,
            sensitivity,
            iso_utc(now),
        ),
    )
    topic_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return topic_id


async def _one(sql: str, params: tuple[object, ...]) -> aiosqlite.Row | None:
    cursor = await db.get_conn().execute(sql, params)
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def _write(sql: str, params: tuple[object, ...]) -> int:
    """Run one write in its own transaction; return how many rows it changed."""
    async with db.transaction() as conn:
        cursor = await conn.execute(sql, params)
        changed = cursor.rowcount
        await cursor.close()
    return changed


async def count_unlinked_topics(conn: aiosqlite.Connection, stored_turn_ids_sql: str) -> int:
    """Count the topics with no link to a stored turn whose correlation id they carry.

    Such a topic would survive the deletion of its turn (Plan 0085 D-8). One whose turn was never
    stored has nothing to link and is not counted. Used by the health check.

    Args:
        conn: An open connection.
        stored_turn_ids_sql: A ``SELECT`` of the correlation ids of the stored turns (the record
            store's ``STORED_TURN_CORRELATION_IDS_SQL``).
    """
    cursor = await conn.execute(
        "SELECT COUNT(*) FROM pending_topics WHERE source_turn_id IS NULL "  # noqa: S608
        f"AND correlation_id IN ({stored_turn_ids_sql})"
    )
    row = await cursor.fetchone()
    await cursor.close()
    return 0 if row is None else int(row[0])


async def next_unnamed() -> tuple[int, str] | None:
    """Return the unnamed topic to name next (fewest failed tries, then oldest), or ``None``."""
    row = await _one(
        "SELECT id, heard FROM pending_topics WHERE state = 'unnamed' "
        "ORDER BY naming_attempts, id LIMIT 1",
        (),
    )
    return None if row is None else (int(row[0]), str(row[1]))


async def count_naming_failure(topic_id: int) -> int:
    """Count one failed naming of an unnamed topic; return its failures, or 0 if it is named."""
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "UPDATE pending_topics SET naming_attempts = naming_attempts + 1 "
            "WHERE id = ? AND state = 'unnamed' RETURNING naming_attempts",
            (topic_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
    return 0 if row is None else int(row[0])


async def set_topic(topic_id: int, topic: str) -> bool:
    """Name an unnamed topic and forget its words; ``False`` if it is no longer unnamed."""
    return (
        await _write(
            "UPDATE pending_topics SET topic = ?, heard = NULL, state = 'open' "
            "WHERE id = ? AND state = 'unnamed'",
            (topic, topic_id),
        )
        == 1
    )


async def topic_texts(
    owner_entity_id: int, *, include_archived: bool = False
) -> list[tuple[int, str, str]]:
    """The owner's topics as ``(id, topic or words, sensitivity)``, for ``forget_scope``.

    Args:
        owner_entity_id: The owner.
        include_archived: Also the topics already set aside (a deletion reaches them too).
    """
    cursor = await db.get_conn().execute(
        "SELECT id, COALESCE(topic, heard, ''), sensitivity FROM pending_topics "
        "WHERE owner_entity_id = ? AND (? OR archived_at IS NULL)",
        (owner_entity_id, int(include_archived)),
    )
    rows = [(int(row[0]), str(row[1]), str(row[2])) for row in await cursor.fetchall()]
    await cursor.close()
    return rows


async def upcoming_topics(owner_entity_id: int, *, today: date) -> list[str]:
    """The owner's named, ``normal`` topics still to come, soonest first (Plan 0096, ADR 0044).

    A topic not named yet (the owner's own words), already asked, set aside or due before *today*
    is left out, and so is every ``medical`` one.

    Args:
        owner_entity_id: The owner.
        today: The household's local day.
    """
    cursor = await db.get_conn().execute(
        "SELECT topic FROM pending_topics WHERE owner_entity_id = ? AND state = 'open' "
        "AND sensitivity = 'normal' AND archived_at IS NULL AND due_day >= ? ORDER BY due_day, id",
        (owner_entity_id, today.isoformat()),
    )
    topics = [str(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    return topics


async def archived_topics() -> list[tuple[int, str, str]]:
    """Every topic set aside as ``(id, archived_at, topic or words)``, for ``archive list``."""
    cursor = await db.get_conn().execute(
        "SELECT id, archived_at, COALESCE(topic, heard, '') FROM pending_topics "
        "WHERE archived_at IS NOT NULL ORDER BY archived_at, id"
    )
    rows = [(int(row[0]), str(row[1]), str(row[2])) for row in await cursor.fetchall()]
    await cursor.close()
    return rows


async def delete_topic_row(conn: aiosqlite.Connection, row_id: int) -> int:
    """Delete one pending topic for good, inside the caller's transaction (Plan 0086 D-12).

    Only ``deletion_register`` calls it, under the deletion protocol.

    Returns:
        How many rows went (0 when it was already gone: a replay is idempotent).
    """
    cursor = await conn.execute("DELETE FROM pending_topics WHERE id = ?", (row_id,))
    deleted = max(cursor.rowcount, 0)
    await cursor.close()
    return deleted


async def archive_topics(conn: aiosqlite.Connection, topic_ids: Sequence[int], *, at: str) -> int:
    """Set pending topics aside, inside the caller's transaction (Plan 0086 D-7).

    An archived topic is never greeted; it still expires two days after its due day.

    Args:
        conn: The connection of an open ``db.transaction()``.
        topic_ids: The topics to set aside.
        at: The archive instant (32-character UTC).

    Returns:
        How many topics were set aside.
    """
    values = tuple(sorted({int(topic_id) for topic_id in topic_ids}))
    if not values:
        return 0
    marks = ", ".join("?" for _ in values)
    cursor = await conn.execute(
        f"UPDATE pending_topics SET archived_at = ? "  # noqa: S608 - placeholders only
        f"WHERE id IN ({marks}) AND archived_at IS NULL AND sensitivity = 'normal'",
        (at, *values),
    )
    changed = max(cursor.rowcount, 0)
    await cursor.close()
    return changed


async def restore_archived_topics(conn: aiosqlite.Connection, *, at: str) -> int:
    """Bring back every topic set aside at *at*, inside the caller's transaction.

    Args:
        conn: The connection of an open ``db.transaction()``.
        at: The archive instant of the group to restore.

    Returns:
        How many topics came back.
    """
    cursor = await conn.execute(
        "UPDATE pending_topics SET archived_at = NULL WHERE archived_at = ?", (at,)
    )
    changed = max(cursor.rowcount, 0)
    await cursor.close()
    return changed


async def drop(topic_id: int) -> None:
    """Delete one topic (one the model could not name)."""
    await _write("DELETE FROM pending_topics WHERE id = ?", (topic_id,))


async def due_topic(
    owner_entity_id: int, *, today: date, normal_only: bool = False
) -> PendingTopic | None:
    """Return the owner's oldest open topic a greeting of *today* may ask about (D-4, D-8).

    Args:
        owner_entity_id: The owner.
        today: The household's local day.
        normal_only: Leave the ``medical`` topics out (their consent is missing).

    Returns:
        The open topic due one or two days before today with the oldest due day, or ``None``.
    """
    oldest, newest = follow_up_due_days(today)
    row = await _one(
        "SELECT id, topic, due_day, sensitivity FROM pending_topics "
        "WHERE owner_entity_id = ? AND state = 'open' AND archived_at IS NULL "
        "AND due_day BETWEEN ? AND ? "
        "AND (? = 0 OR sensitivity = 'normal') ORDER BY due_day, id LIMIT 1",
        (owner_entity_id, oldest.isoformat(), newest.isoformat(), int(normal_only)),
    )
    if row is None:
        return None
    return PendingTopic(
        id=int(row[0]),
        topic=str(row[1]),
        due_day=date.fromisoformat(str(row[2])),
        sensitivity=cast("PendingSensitivity", str(row[3])),
    )


def _day_bounds(today: date) -> tuple[str, str]:
    """The UTC bounds of one household day, comparable as text with ``asked_at``."""
    return window_utc_bounds(DayWindow(start=today, end=today), household_zone())


async def asked_today(owner_entity_id: int, *, today: date) -> bool:
    """Whether a topic of the owner was already asked on the household's *today* (D-8)."""
    start, end = _day_bounds(today)
    row = await _one(
        "SELECT 1 FROM pending_topics WHERE owner_entity_id = ? AND state = 'asked' "
        "AND asked_at >= ? AND asked_at < ? LIMIT 1",
        (owner_entity_id, start, end),
    )
    return row is not None


async def mark_asked(topic_id: int, *, now: datetime) -> bool:
    """Move an open topic to ``asked``, once per household day and owner (compare-and-set).

    Returns:
        ``False`` when the topic was not open, or another topic of the same owner was already
        asked on this household day (two sessions racing never ask two topics, D-8).
    """
    start, end = _day_bounds(household_day(now))
    return (
        await _write(
            "UPDATE pending_topics SET state = 'asked', asked_at = ? "
            "WHERE id = ? AND state = 'open' AND archived_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM pending_topics AS other "
            "WHERE other.owner_entity_id = pending_topics.owner_entity_id "
            "AND other.state = 'asked' AND other.asked_at >= ? AND other.asked_at < ?)",
            (iso_utc(now), topic_id, start, end),
        )
        == 1
    )


async def delete_expired(*, today: date) -> int:
    """Delete every topic more than two days past its due day, asked or not (D-5).

    Args:
        today: The household's local day.

    Returns:
        How many rows were deleted.
    """
    oldest, _newest = follow_up_due_days(today)
    return await _write("DELETE FROM pending_topics WHERE due_day < ?", (oldest.isoformat(),))


_TOPIC_EXPORT_COLUMNS = (
    "id",
    "owner_entity_id",
    "source_record_id",
    "source_turn_id",
    "said_day",
    "due_day",
    "topic",
    "heard",
    "state",
    "sensitivity",
    "created_at",
    "asked_at",
    "archived_at",
)


async def topics_for_export() -> StoredRows:
    """Every pending topic, archived ones included, for an export (Plan 0087 D-5)."""
    return await fetch_stored_rows(
        _TOPIC_EXPORT_COLUMNS,
        f"SELECT {', '.join(_TOPIC_EXPORT_COLUMNS)} FROM pending_topics ORDER BY id",  # noqa: S608
    )
