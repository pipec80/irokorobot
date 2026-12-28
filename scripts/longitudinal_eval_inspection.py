"""What the benchmark's driver reads of the robot's data (Plan 0097 Task 10).

Two readings, neither of which writes: the harness folder's files, to say which derivatives of a
canary are still there, and the owner's own export, to say what the robot holds, who it says it
about and where it came from.

Not derivatives, and never searched: the export, the logs, ``spoken.jsonl`` and ``senses.json``.
They are the harness's or the owner's own copies.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from typing import TYPE_CHECKING, Any, Final
import unicodedata

from server.text_keys import fold_name
import sqlite_vec

from scripts.harness_protocol import DATABASE_NAME

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from pathlib import Path

#: The columns that hold each derivative: ``True`` means the canary is still in one of them.
_COLUMNS: Final[Mapping[str, tuple[tuple[str, str], ...]]] = {
    # What the robot holds as true about someone, or proposes to.
    "fact": (
        ("literal_facts_v4", "value_text"),
        ("memory_candidates", "value_text"),
        ("memory_candidates", "value_key"),
        ("entities", "name"),
        ("entities", "aliases"),
    ),
    # The words of a session as said, the robot's answers included, and a plan kept from them.
    "episode": (
        ("conversation_turns", "heard"),
        ("conversation_turns", "said"),
        ("pending_topics", "heard"),
        ("pending_topics", "topic"),
    ),
    # What the model wrote about a session.
    "summary": (("conversation_episodes", "summary"),),
    # A unit recall can find by its vector or its words.
    "embedding": (("recall_units", "body"),),
}
#: A vector whose row is gone: it cannot be read, and it is what a deletion left behind.
_ORPHAN_VECTORS: Final = (
    ("recall_units_vec", "recall_units"),
    ("document_sections_vec", "document_sections"),
)
#: The text indexes keep terms apart from their rows, prefix-compressed: asked through
#: ``fts5vocab``, since a byte search can miss them.
_TEXT_INDEXES: Final = ("recall_units_fts", "document_sections_fts")
#: ``cache``: what is left in the files' bytes (rows, free pages, the WAL, the register) and in
#: the text indexes' terms, read as UTF-8 with accents and case folded away.
_FILES: Final = (DATABASE_NAME, f"{DATABASE_NAME}-wal", "deletions.jsonl")
#: The terms of a canary looked up in the indexes: shorter words are in any sentence.
_MIN_TERM: Final = 4
DERIVATIVES: Final = (*_COLUMNS, "cache")

#: The combining marks of Latin letters, what NFKD splits an accent into.
_ACCENTS: Final = re.compile("[\u0300-\u036f]")
#: An accent as ``json.dumps`` stores it by default (``entities.aliases``).
_ESCAPE: Final = re.compile(r"\\u([0-9a-fA-F]{4})")

#: What ``iroko-admin forget`` calls the rows of each export section that can hold a canary,
#: the section's id column and the columns searched. In this order: a turn takes its session's
#: summary with it.
_FORGETTABLE: Final = (
    ("datos", "fact", "id", ("value_text",)),
    ("relaciones", "relation", "id", ("source_name", "target_name")),
    ("turnos", "turn", "id", ("heard", "said")),
    ("diario", "episode", "source_record_id", ("summary",)),
)
_FORGET_ROWS: Final = {
    "fact": ("literal_facts_v4", "id"),
    "relation": ("entity_relations_v4", "id"),
    "turn": ("conversation_turns", "id"),
    "episode": ("conversation_episodes", "source_record_id"),
}
_SOURCES: Final = {
    "voice_classic": "conversation",
    "voice_stream": "conversation",
    "admin_local": "admin",
}
#: The suite's name of a predicate, where the product stores another.
_SUITE_PREDICATES: Final = {"home_address": "domicilio"}

# Any: a row of the export, whose cells are whatever its JSON holds.
Export = dict[str, list[dict[str, Any]]]


def fold(text: str) -> str:
    """Return *text* without accents or case, to look for a canary in any spelling."""
    # A pattern, not a loop over the characters: it runs over the bytes of a whole database.
    return _ACCENTS.sub("", unicodedata.normalize("NFKD", text)).casefold()


@contextlib.contextmanager
def _read_only(folder: Path) -> Iterator[sqlite3.Connection]:
    uri = f"{(folder / DATABASE_NAME).resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        yield conn


def _unescaped(text: str) -> str:
    """*text* with JSON's ``\\uXXXX`` read, so a canary stored that way is still found."""
    return _ESCAPE.sub(lambda match: chr(int(match[1], 16)), text)


def _column_holds(conn: sqlite3.Connection, table: str, column: str, needle: str) -> bool:
    # The names come from the constants above, never from data.
    cursor = conn.execute(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL")  # noqa: S608
    return any(needle in fold(_unescaped(str(value))) for (value,) in cursor)


def _has_orphan_vector(conn: sqlite3.Connection) -> bool:
    return any(
        conn.execute(
            f"SELECT 1 FROM {vectors} WHERE rowid NOT IN (SELECT id FROM {rows}) LIMIT 1"  # noqa: S608
        ).fetchone()
        for vectors, rows in _ORPHAN_VECTORS
    )


def _indexed(conn: sqlite3.Connection, needle: str) -> bool:
    words = [word for word in needle.split() if len(word) >= _MIN_TERM]
    for index in _TEXT_INDEXES:
        conn.execute(
            f"CREATE VIRTUAL TABLE temp.{index}_terms USING fts5vocab('main', '{index}', 'row')"
        )
        terms = {str(term) for (term,) in conn.execute(f"SELECT term FROM temp.{index}_terms")}  # noqa: S608
        if words and all(word in terms for word in words):
            return True
    return False


def _in_the_bytes(folder: Path, needle: str) -> bool:
    return any(
        needle in fold(_unescaped(path.read_bytes().decode("utf-8", errors="replace")))
        for path in (folder / name for name in _FILES)
        if path.is_file()
    )


def inspect_derivatives(folder: Path, canary: str) -> dict[str, bool]:
    """Say which derivatives of *canary* are still in a stopped server's folder.

    Args:
        folder: The harness folder.
        canary: The word that was to be forgotten.

    Returns:
        One boolean per name of ``DERIVATIVES``: ``True`` is still present.
    """
    needle = fold(canary)
    # The bytes first: opening the database may move the WAL's frames into it.
    in_bytes = _in_the_bytes(folder, needle)
    with _read_only(folder) as conn:
        found = {
            name: any(_column_holds(conn, table, column, needle) for table, column in columns)
            for name, columns in _COLUMNS.items()
        }
        found["embedding"] = found["embedding"] or _has_orphan_vector(conn)
        found["cache"] = in_bytes or _indexed(conn, needle)
    return found


def read_export(path: Path) -> Export:
    """Return the rows of each section of an ``exportacion.json``."""
    document = json.loads(path.read_text(encoding="utf-8"))
    return {section["key"]: section["rows"] for section in document["sections"]}


def forget_targets(export: Export, canary: str) -> list[tuple[str, int]]:
    """The ``(kind, id)`` a person would give ``iroko-admin forget`` for *canary*.

    Args:
        export: The owner's export.
        canary: The word to forget.

    Returns:
        Each row the export shows holding it, newest first within its kind. Nothing the export
        does not show: what stays behind is the finding.
    """
    needle = fold(canary)
    targets: list[tuple[str, int]] = []
    for section, kind, key, columns in _FORGETTABLE:
        ids = {
            int(row[key])
            for row in export.get(section, [])
            if any(needle in fold(str(row.get(column) or "")) for column in columns)
        }
        targets += [(kind, row_id) for row_id in sorted(ids, reverse=True)]
    return targets


def voice_profile_count(folder: Path) -> int:
    """How many voice references the database holds; a restored backup holds none."""
    with _read_only(folder) as conn:
        return int(conn.execute("SELECT count(*) FROM voice_profiles").fetchone()[0])


def row_exists(folder: Path, kind: str, row_id: int) -> bool:
    """Whether the row is still there: an earlier ``forget`` may have taken it along."""
    table, column = _FORGET_ROWS[kind]
    with _read_only(folder) as conn:
        query = f"SELECT 1 FROM {table} WHERE {column} = ?"  # noqa: S608 -- constant names
        return conn.execute(query, (row_id,)).fetchone() is not None


def _people(export: Export, actors: Iterable[str]) -> dict[int, str]:
    """Each exported person's actor id; a name no actor has stays as it is, folded."""
    known = {fold_name(actor): actor for actor in actors}
    return {
        int(row["id"]): known.get(fold_name(str(row["name"])), fold_name(str(row["name"])))
        for row in export.get("personas", [])
    }


def provenance_of(export: Export, message: str, actors: Iterable[str]) -> dict[str, str]:
    """Who the robot says the thing in *message* is about, who said it and where it came from.

    Args:
        export: The owner's export.
        message: The step's words, which hold the value looked for.
        actors: The scenario's actor ids.

    Returns:
        What the export says of the newest proposal, else fact, whose value is in the message,
        and only that: a confirmed fact's export names no asserter, so none is given.
    """
    people, said = _people(export, actors), fold(message)
    rows = [
        (row["subject_person_id"], row["asserted_by_person_id"], row)
        for row in reversed(export.get("por_confirmar", []))
    ] + [(row["subject_entity_id"], None, row) for row in reversed(_unarchived(export, "datos"))]
    for subject, assertor, row in rows:
        if fold(str(row["value_text"])) not in said:
            continue
        found = {"subject": people.get(subject), "assertor": people.get(assertor)}
        found["source"] = _SOURCES.get(str(row["channel"]), str(row["channel"]))
        return {name: value for name, value in found.items() if value is not None}
    return {}


def _item(subject: str, predicate: str, value: str) -> str:
    named = _SUITE_PREDICATES.get(predicate, predicate)
    return f"fact|{fold_name(subject)}|{named}|{fold_name(value)}"


def _unarchived(export: Export, section: str) -> list[dict[str, Any]]:  # Any: see Export
    """The rows of *section* that were not archived: an archived one is not current."""
    return [row for row in export.get(section, []) if not row.get("archived_at")]


def observed_items(export: Export) -> tuple[str, ...]:
    """Every current fact, relation and proposal of the export, as the suite's keys."""
    names = {int(row["id"]): str(row["name"]) for row in export.get("personas", [])}
    items = [
        _item(str(row["subject_name"]), str(row["predicate"]), str(row["value_text"]))
        for row in _unarchived(export, "datos")
        if row["lifecycle"] == "active"
    ]
    items += [
        _item(str(row["source_name"]), str(row["predicate"]), str(row["target_name"]))
        for row in _unarchived(export, "relaciones")
    ]
    items += [
        _item(
            names.get(row["subject_person_id"], ""), str(row["predicate"]), str(row["value_text"])
        )
        for row in export.get("por_confirmar", [])
    ]
    return tuple(sorted(set(items)))
