"""The distance of named vectors never reads the owner's whole partition (Plan 0097, F-1)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest
from server.memory.retrieval import named_distances_sql
import sqlite_vec

if TYPE_CHECKING:
    from collections.abc import Iterator

_OWNER = 1
_OTHER = 2


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    connection.execute(
        "CREATE VIRTUAL TABLE units_vec USING vec0(owner_entity_id integer partition key, "
        "sensitivity text, embedding float[2] distance_metric=cosine)"
    )
    connection.executemany(
        "INSERT INTO units_vec (rowid, owner_entity_id, sensitivity, embedding) VALUES (?, ?, ?, ?)",
        [
            (1, _OWNER, "normal", sqlite_vec.serialize_float32([1.0, 0.0])),
            (2, _OWNER, "normal", sqlite_vec.serialize_float32([0.0, 1.0])),
            (3, _OTHER, "normal", sqlite_vec.serialize_float32([1.0, 0.0])),
        ],
    )
    yield connection
    connection.close()


def _params(ids: list[int]) -> tuple[object, ...]:
    return (*ids, sqlite_vec.serialize_float32([1.0, 0.0]), _OWNER)


@pytest.mark.parametrize("ids", [[1], [1, 2], [1, 2, 3, 99]])
def test_each_named_vector_is_a_point_read(conn: sqlite3.Connection, ids: list[int]) -> None:
    # sqlite-vec names its plan after the colon: 1 = the whole partition, 2 = one row by its id.
    plan = conn.execute(
        f"EXPLAIN QUERY PLAN {named_distances_sql('units_vec', len(ids))}", _params(ids)
    ).fetchall()
    steps = [row[3] for row in plan if "VIRTUAL TABLE" in row[3]]
    assert len(steps) == 1
    assert steps[0].split("VIRTUAL TABLE INDEX ")[1].split(":")[1].startswith("2")


def test_another_owners_and_missing_vectors_are_absent(conn: sqlite3.Connection) -> None:
    ids = [1, 2, 3, 99]
    rows = conn.execute(named_distances_sql("units_vec", len(ids)), _params(ids)).fetchall()
    assert dict(rows) == {1: pytest.approx(0.0), 2: pytest.approx(1.0)}
