"""The document store: the only SQL on the documents' tables (Plan 0088 Task B1, D-8).

Canary rows only.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from server.cognition.authorization import evaluate_authorization
from server.cognition.document_cues import classify_document_cue
from server.cognition.identity_fusion import FusionReason
from server.memory import document_store
from server.memory.declarative import upsert_entity
from server.memory.document_access import document_reply
from server.memory.document_store import DocumentLevel, NewSection, NewSource
from server.settings import settings

from server import db
from tests.unit.test_recall_access import _OWNER, _actor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path
    import sqlite3

pytestmark = pytest.mark.integration

_NOW = "2026-11-23T10:00:00.000000+00:00"
_DIM = 768
_BOTH: frozenset[DocumentLevel] = frozenset({"normal", "sensitive"})
_NORMAL: frozenset[DocumentLevel] = frozenset({"normal"})


@pytest.fixture
async def owners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[int, int]]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "docs.db")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        owner = await upsert_entity(name="Canary Owner", type="person")
        other = await upsert_entity(name="Canary Other", type="person")
        yield owner, other
    finally:
        await db.close_db()
        db._conn = None


def _axis(axis: int) -> list[float]:
    values = [0.0] * _DIM
    values[axis] = 1.0
    return values


def _new(owner: int, title: str, *, level: DocumentLevel = "normal", sha: str = "a") -> NewSource:
    return NewSource(
        owner_entity_id=owner,
        title=title,
        file_sha256=sha * 64,
        format="md",
        level=level,
        channel="admin_local",
        loaded_at=_NOW,
        loaded_by_entity_id=owner,
    )


async def _load(
    owner: int, title: str, bodies: list[str], *, level: DocumentLevel = "normal", sha: str = "a"
) -> int:
    sections = [NewSection(position=i, heading="", body=b) for i, b in enumerate(bodies)]
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn, source=_new(owner, title, level=level, sha=sha), sections=sections
        )


async def _section_ids(source: int) -> list[int]:
    cursor = await db.get_conn().execute(
        "SELECT id FROM document_sections WHERE source_id = ? ORDER BY position", (source,)
    )
    rows = [int(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    return rows


async def test_insert_stores_the_counts_and_the_hashes(owners: tuple[int, int]) -> None:
    owner, _ = owners
    source = await _load(owner, "Manual canario", ["zzuno filtro", "zzdos tambor"])
    listed = await document_store.sources_of(owner_entity_id=owner)
    assert [(s.id, s.sections, s.characters) for s in listed] == [(source, 2, 24)]
    assert "Manual canario" not in repr(listed[0])


async def test_the_same_file_twice_is_refused(owners: tuple[int, int]) -> None:
    owner, _ = owners
    await _load(owner, "Manual canario", ["zzuno"])
    with pytest.raises(document_store.DocumentExistsError):
        await _load(owner, "Otro titulo", ["zzdos"])


async def test_readable_titles_follow_the_owner_and_the_levels(owners: tuple[int, int]) -> None:
    owner, other = owners
    normal = await _load(owner, "Manual canario", ["zzuno"], sha="a")
    sensitive = await _load(owner, "Guia canaria", ["zzdos"], level="sensitive", sha="b")
    await _load(other, "Ajeno canario", ["zztres"], sha="c")

    only = await document_store.readable_titles(owner_entity_id=owner, levels=_NORMAL)
    assert [(t.source_id, t.title) for t in only] == [(normal, "Manual canario")]
    both = await document_store.readable_titles(owner_entity_id=owner, levels=_BOTH)
    assert sorted((t.source_id, t.title) for t in both) == sorted(
        [(normal, "Manual canario"), (sensitive, "Guia canaria")]
    )


async def _load_at(
    owner: int, title: str, loaded_at: str, *, level: DocumentLevel, sha: str
) -> int:
    source = replace(_new(owner, title, level=level, sha=sha), loaded_at=loaded_at)
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn, source=source, sections=[NewSection(position=0, heading="", body="zzcuerpo")]
        )


async def test_recent_titles_count_and_name_the_newest_first(owners: tuple[int, int]) -> None:
    owner, other = owners
    await _load_at(
        owner, "Primero canario", "2026-11-01T10:00:00.000000+00:00", level="normal", sha="a"
    )
    await _load_at(
        owner, "Tercero canario", "2026-11-03T10:00:00.000000+00:00", level="normal", sha="b"
    )
    await _load_at(
        owner, "Cuarto canario", "2026-11-03T10:00:00.000000+00:00", level="normal", sha="c"
    )
    await _load_at(
        owner, "Secreto canario", "2026-11-09T10:00:00.000000+00:00", level="sensitive", sha="d"
    )
    await _load_at(
        other, "Ajeno canario", "2026-11-10T10:00:00.000000+00:00", level="normal", sha="e"
    )

    normal = await document_store.recent_titles(owner_entity_id=owner, levels=_NORMAL, limit=2)
    both = await document_store.recent_titles(owner_entity_id=owner, levels=_BOTH, limit=10)

    # The same instant ties on the id, newest id first; the count ignores the limit.
    assert (normal.count, normal.titles) == (3, ("Cuarto canario", "Tercero canario"))
    assert (both.count, both.titles) == (
        4,
        ("Secreto canario", "Cuarto canario", "Tercero canario", "Primero canario"),
    )
    assert "canario" not in repr(both)


async def test_recent_titles_of_nobody_are_empty(owners: tuple[int, int]) -> None:
    owner, _ = owners

    empty = await document_store.recent_titles(owner_entity_id=owner, levels=_BOTH, limit=5)

    assert (empty.count, empty.titles) == (0, ())


async def test_word_hits_filter_by_owner_level_and_source(owners: tuple[int, int]) -> None:
    owner, other = owners
    first = await _load(owner, "Manual canario", ["zzfiltro uno", "zzotro"], sha="a")
    second = await _load(owner, "Guia canaria", ["zzfiltro dos"], level="sensitive", sha="b")
    await _load(other, "Ajeno", ["zzfiltro ajeno"], sha="c")
    (first_hit, _), (second_hit,) = await _section_ids(first), await _section_ids(second)

    async def hits(levels: frozenset[DocumentLevel], sources: list[int] | None) -> list[int]:
        return await document_store.section_lexical_hits(
            owner_entity_id=owner, terms=["zzfiltro"], levels=levels, source_ids=sources, limit=10
        )

    assert sorted(await hits(_BOTH, None)) == sorted([first_hit, second_hit])
    assert await hits(_NORMAL, None) == [first_hit]
    assert await hits(_BOTH, [second]) == [second_hit]


async def test_vector_hits_and_distances_stay_inside_the_scope(owners: tuple[int, int]) -> None:
    owner, other = owners
    first = await _load(owner, "Manual canario", ["zzuno", "zzdos"], sha="a")
    alien = await _load(other, "Ajeno", ["zzajeno"], sha="c")
    near, far = await _section_ids(first)
    (alien_section,) = await _section_ids(alien)
    assert await document_store.store_section_vector(near, _axis(0), model="m")
    assert await document_store.store_section_vector(far, _axis(1), model="m")
    assert await document_store.store_section_vector(alien_section, _axis(0), model="m")

    hits = await document_store.section_vector_hits(
        owner_entity_id=owner, vector=_axis(0), levels=_NORMAL, source_ids=[first], k=5
    )
    assert [section for section, _ in hits] == [near, far]
    distances = await document_store.section_distances_of(
        [near, far, alien_section], _axis(0), owner_entity_id=owner
    )
    assert set(distances) == {near, far}
    assert distances[near] == pytest.approx(0.0)


async def test_sections_by_id_applies_the_delivery_filter(owners: tuple[int, int]) -> None:
    owner, _ = owners
    kept = await _load(owner, "Manual canario", ["zzuno"], sha="a")
    gone = await _load(owner, "Receta canaria", ["zzdos"], sha="b")
    secret = await _load(owner, "Guia canaria", ["zztres"], level="sensitive", sha="c")
    ids = [*(await _section_ids(kept)), *(await _section_ids(gone)), *(await _section_ids(secret))]
    async with db.transaction() as conn:
        assert await document_store.delete_source_row(conn, gone) == 1

    found = await document_store.sections_by_id(ids, owner_entity_id=owner, levels=_NORMAL)

    assert [(s.source_id, s.title, s.body) for s in found] == [(kept, "Manual canario", "zzuno")]
    assert "zzuno" not in repr(found[0])


async def test_a_section_carries_its_pages_confidence_and_language(
    owners: tuple[int, int],
) -> None:
    owner, _ = owners
    sections = [
        NewSection(
            position=0,
            heading="",
            body="zzuno",
            page_from=2,
            page_to=3,
            ocr_confidence=0.75,
            language="en",
        ),
        NewSection(position=1, heading="", body="zzdos"),
    ]
    async with db.transaction() as conn:
        source = await document_store.insert_source(
            conn, source=_new(owner, "Manual canario"), sections=sections
        )
    ids = await _section_ids(source)

    found = await document_store.sections_by_id(ids, owner_entity_id=owner, levels=_NORMAL)

    assert [(s.page_from, s.page_to, s.ocr_confidence, s.language) for s in found] == [
        (2, 3, 0.75, "en"),
        (None, None, None, None),
    ]


async def test_the_word_index_reads_the_folded_lexical_body_and_the_body_stays(
    owners: tuple[int, int],
) -> None:
    owner, _ = owners
    body = "Zzcanarina quinientos miligramos c/8h"
    source = await _load(owner, "Manual canario", [body])
    (section,) = await _section_ids(source)
    cursor = await db.get_conn().execute(
        "SELECT body, lexical_body FROM document_sections WHERE id = ?", (section,)
    )
    row = await cursor.fetchone()
    await cursor.close()

    assert row is not None
    assert row[0] == body
    assert row[1] == "Zzcanarina 500 mg cada 8 h"
    for term in ("500", "mg", "zzcanarina"):
        assert await document_store.section_lexical_hits(
            owner_entity_id=owner, terms=[term], levels=_NORMAL, source_ids=None, limit=5
        ) == [section]
    assert not await document_store.section_lexical_hits(
        owner_entity_id=owner, terms=["quinientos"], levels=_NORMAL, source_ids=None, limit=5
    )


async def test_the_store_marks_each_section_with_its_language(owners: tuple[int, int]) -> None:
    owner, _ = owners
    bodies = [
        "Vacíe el depósito de polvo cuando esté lleno y limpie los filtros.",
        "Empty the dust bin when it is full and clean the filters of the unit.",
        "Esvazie o depósito de pó quando estiver cheio e limpe os filtros da unidade.",
        "zzcanario qqfiltro",
    ]
    source = await _load(owner, "Manual trilingue", bodies)

    found = await document_store.sections_by_id(
        await _section_ids(source), owner_entity_id=owner, levels=_NORMAL
    )

    assert [s.language for s in found] == ["es", "en", "pt", None]


async def test_a_language_given_by_the_caller_is_kept(owners: tuple[int, int]) -> None:
    owner, _ = owners
    sections = [NewSection(position=0, heading="", body="Empty the dust bin.", language="pt")]
    async with db.transaction() as conn:
        source = await document_store.insert_source(
            conn, source=_new(owner, "Manual canario"), sections=sections
        )

    (found,) = await document_store.sections_by_id(
        await _section_ids(source), owner_entity_id=owner, levels=_NORMAL
    )

    assert found.language == "pt"


@pytest.mark.parametrize(
    "version, expected",
    [(None, document_store.current_pipeline_version()), ("p-test-1", "p-test-1")],
)
async def test_a_source_stores_its_pipeline_version(
    owners: tuple[int, int], version: str | None, expected: str
) -> None:
    owner, _ = owners
    new = _new(owner, "Manual canario")
    if version is not None:
        new = replace(new, pipeline_version=version)
    async with db.transaction() as conn:
        source = await document_store.insert_source(
            conn, source=new, sections=[NewSection(position=0, heading="", body="zzuno")]
        )
    cursor = await db.get_conn().execute(
        "SELECT pipeline_version FROM document_sources WHERE id = ?", (source,)
    )
    row = await cursor.fetchone()
    await cursor.close()

    assert row is not None
    assert row[0] == expected


async def test_the_model_guard_and_the_refused_sections(
    owners: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, _ = owners
    monkeypatch.setattr(settings, "embedding_model", "model-b")
    source = await _load(owner, "Manual canario", ["zzuno", "zzdos", "zztres"])
    old, refused, pending = await _section_ids(source)
    await document_store.store_section_vector(old, _axis(0), model="model-a")
    assert await document_store.mark_section_refused(refused, model="model-b")

    assert await document_store.count_sections_of_another_model(owner) == 1
    assert [s for s, _ in await document_store.sections_without_vector(10)] == [old, pending]
    async with db.transaction() as conn:
        health = await document_store.document_index_health(conn)
    assert health.sections_refused == 1
    assert health.sections_without_vector == 1
    assert health.sections_of_another_model == 1
    assert health.vectors_without_section == 0
    assert health.sections_without_fts_row == 0


async def test_the_bodies_of_an_owner_are_read_at_the_query_and_no_other_row_is_fetched(
    owners: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The near-duplicate check compares the owner's own text only: the query filters, not Python."""
    import aiosqlite  # noqa: PLC0415 - only this test spies on the cursor

    owner, other = owners
    mine = await _load(owner, "Mine", ["uno", "dos"], sha="a")
    await _load(other, "Theirs", ["tres", "cuatro", "cinco", "seis", "siete"], sha="b")
    fetched: list[int] = []
    real_fetchall = aiosqlite.Cursor.fetchall

    async def spy(self: aiosqlite.Cursor) -> list[sqlite3.Row]:
        rows = list(await real_fetchall(self))
        fetched.append(len(rows))
        return rows

    monkeypatch.setattr(aiosqlite.Cursor, "fetchall", spy)

    bodies = await document_store.section_bodies_of(owner_entity_id=owner)

    assert bodies == {mine: ["uno", "dos"]}
    assert fetched == [2]  # the other owner's five rows never left the database


async def test_the_listing_question_reads_the_real_store(owners: tuple[int, int]) -> None:
    """``document_reply`` with its own read (no double): the call shape is the store's."""
    for number in range(_OWNER):  # entity ids up to the test actor's person id
        await upsert_entity(name=f"Canary {number}", type="person")
    await _load_at(_OWNER, "Informe canario", _NOW, level="normal", sha="f")
    cue = classify_document_cue("¿Qué documentos tienes?")
    assert cue is not None
    async with httpx.AsyncClient() as client:
        reply = await document_reply(
            _actor(),
            cue,
            question="¿Qué documentos tienes?",
            faces=FusionReason.FACE_ONLY,
            correlation_id=uuid4(),
            now=datetime(2026, 11, 24, 10, tzinfo=UTC),
            client=client,
            policy=evaluate_authorization,
            audit=AsyncMock(),
        )
    assert reply.found
    assert reply.text == "Tienes 1 documento: Informe canario; pregúntame por un nombre o un tema."
