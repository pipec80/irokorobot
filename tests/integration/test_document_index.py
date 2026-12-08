"""Fitting sections to the model's window and embedding them (Plan 0088 Task B2, D-10).

Ollama is a ``MockTransport`` double; canary rows only.
"""

from __future__ import annotations

from dataclasses import replace
import json
import math
from typing import TYPE_CHECKING

import httpx
import pytest
from server.memory import document_sections, document_store
from server.memory.declarative import upsert_entity
from server.memory.document_extract import DocumentRefusedError
from server.memory.document_index import backfill_sections, embed_section, fit_sections
from server.memory.document_sections import TABLE_SECTION_MAX_CHARS, split_body
from server.memory.document_store import NewSection, NewSource
from server.settings import settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = "2026-11-23T10:00:00.000000+00:00"
_VECTOR = [1.0] + [0.0] * 767


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "docs.db")
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")
    db._conn = None
    try:
        await db.open_db()
        await db.run_migrations()
        yield await upsert_entity(name="Canary Owner", type="person")
    finally:
        await db.close_db()
        db._conn = None


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _words_as_tokens(request: httpx.Request) -> httpx.Response:
    """A model whose tokens are words and whose window is 512 (counts capped there)."""
    payload = json.loads(request.content)
    words = len(str(payload["input"]).split())
    if payload.get("truncate") is False and words > 512:
        return httpx.Response(400, json={"error": "the input length exceeds the context length"})
    return httpx.Response(200, json={"embeddings": [_VECTOR], "prompt_eval_count": min(words, 512)})


def _chars_as_tokens(request: httpx.Request) -> httpx.Response:
    """A model that reads figures at two characters per token (the ratio measured, Task B0)."""
    payload = json.loads(request.content)
    tokens = math.ceil(len(str(payload["input"])) / 2)
    if payload.get("truncate") is False and tokens > 512:
        return httpx.Response(400, json={"error": "the input length exceeds the context length"})
    return httpx.Response(
        200, json={"embeddings": [_VECTOR], "prompt_eval_count": min(tokens, 512)}
    )


def _recording(inputs: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    """The words-as-tokens model, noting every text it is asked to embed."""

    def handler(request: httpx.Request) -> httpx.Response:
        inputs.append(str(json.loads(request.content)["input"]))
        return _words_as_tokens(request)

    return handler


async def _store(
    owner: int,
    sections: list[NewSection],
    *,
    stored_format: document_store.DocumentFormat = "txt",
    pipeline_version: str | None = None,
    sha: str = "e" * 64,
) -> list[int]:
    source = NewSource(
        owner_entity_id=owner,
        title="Manual canario",
        file_sha256=sha,
        format=stored_format,
        level="normal",
        channel="admin_local",
        loaded_at=_NOW,
        loaded_by_entity_id=owner,
    )
    if pipeline_version is not None:
        source = replace(source, pipeline_version=pipeline_version)
    async with db.transaction() as conn:
        source_id = await document_store.insert_source(conn, source=source, sections=sections)
    cursor = await db.get_conn().execute(
        "SELECT id FROM document_sections WHERE source_id = ? ORDER BY position", (source_id,)
    )
    ids = [int(row[0]) for row in await cursor.fetchall()]
    await cursor.close()
    return ids


async def _sections(owner: int, bodies: list[str]) -> list[int]:
    return await _store(
        owner, [NewSection(position=i, heading="", body=b) for i, b in enumerate(bodies)]
    )


async def test_a_section_the_model_counts_over_the_window_is_cut_before_insert() -> None:
    long_body = " ".join(["zz"] * 700)
    sections = [NewSection(0, "H", "zzcorta"), NewSection(1, "H", long_body)]

    async with _client(_words_as_tokens) as client:
        fitted = await fit_sections(client, sections)

    assert [s.position for s in fitted] == list(range(len(fitted)))
    assert len(fitted) >= 3
    assert all(len(s.body.split()) < 512 for s in fitted)
    assert sum(len(s.body.split()) for s in fitted) == 701
    assert {s.heading for s in fitted} == {"H"}


async def test_with_ollama_down_the_sections_are_kept_as_given() -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    sections = [NewSection(0, "", "zzuno")]
    async with _client(down) as client:
        assert await fit_sections(client, sections) == sections


async def test_a_refused_embedding_leaves_the_section_lexical_and_counted(owner: int) -> None:
    (section,) = await _sections(owner, [" ".join(["z"] * 600)])

    async with _client(_words_as_tokens) as client:
        assert not await embed_section(client, section, " ".join(["z"] * 600))
        assert await backfill_sections(client) == 0

    async with db.transaction() as conn:
        health = await document_store.document_index_health(conn)
    assert health.sections_refused == 1
    hits = await document_store.section_lexical_hits(
        owner_entity_id=owner, terms=["z"], levels=frozenset({"normal"}), source_ids=None, limit=5
    )
    assert hits == [section]


async def test_the_backfill_embeds_the_sections_without_a_vector(owner: int) -> None:
    first, second = await _sections(owner, ["zzuno", "zzdos"])

    async with _client(_words_as_tokens) as client:
        assert await backfill_sections(client) == 2

    assert await document_store.sections_without_vector(10) == []
    assert set(
        await document_store.section_distances_of([first, second], _VECTOR, owner_entity_id=owner)
    ) == {first, second}


async def test_a_section_the_new_model_refuses_leaves_no_vector_of_the_old_one(
    owner: int,
) -> None:
    """Review: an old vector left behind keeps the model guard above zero, words only for ever."""
    (section,) = await _sections(owner, [" ".join(["z"] * 600)])
    assert await document_store.store_section_vector(section, _VECTOR, model="canary-old")

    async with _client(_words_as_tokens) as client:
        assert not await embed_section(client, section, " ".join(["z"] * 600))

    assert await document_store.count_sections_of_another_model(owner) == 0
    assert (
        await document_store.section_distances_of([section], _VECTOR, owner_entity_id=owner) == {}
    )


_TITLE = "Planilla canaria"
_FIRST_CELL = "Fila A1"
_CELLS = [f"Col{i:02d}: {i * 123456789:010d}.{i:02d}" for i in range(1, 51)]
_LONG_ROW = "; ".join([_FIRST_CELL, *_CELLS])  # about 1,100 characters, 51 cells
_SHORT_ROW = "Fila B2; Col01: 1; Col02: 2"


async def _source_id(section_id: int) -> int:
    cursor = await db.get_conn().execute(
        "SELECT source_id FROM document_sections WHERE id = ?", (section_id,)
    )
    row = await cursor.fetchone()
    await cursor.close()
    assert row is not None
    return int(row[0])


async def test_the_embedding_covers_the_title_the_headings_and_the_page(owner: int) -> None:
    body = "zzcuerpo"
    (section,) = await _store(
        owner, [NewSection(0, "Capítulo 1 > Filtros", body, page_from=3, page_to=3)]
    )
    inputs: list[str] = []

    async with _client(_recording(inputs)) as client:
        assert await embed_section(client, section, body)

    assert inputs == [f"Manual canario · Capítulo 1 > Filtros · página 3\n{body}"]


@pytest.mark.parametrize(
    "heading, page, header",
    [
        ("", None, "Manual canario"),
        ("Filtros", None, "Manual canario · Filtros"),
        ("", 7, "Manual canario · página 7"),
    ],
)
async def test_the_header_omits_what_the_section_does_not_have(
    owner: int, heading: str, page: int | None, header: str
) -> None:
    (section,) = await _store(
        owner, [NewSection(0, heading, "zzcuerpo", page_from=page, page_to=page)]
    )
    inputs: list[str] = []

    async with _client(_recording(inputs)) as client:
        assert await embed_section(client, section, "zzcuerpo")

    assert inputs == [f"{header}\nzzcuerpo"]


async def test_the_backfill_embeds_the_same_header_and_body(owner: int) -> None:
    await _store(owner, [NewSection(0, "Filtros", "zzcuerpo", page_from=2, page_to=2)])
    inputs: list[str] = []

    async with _client(_recording(inputs)) as client:
        assert await backfill_sections(client) == 1

    assert inputs == ["Manual canario · Filtros · página 2\nzzcuerpo"]


async def test_the_header_counts_inside_the_window_and_the_body_is_what_is_cut() -> None:
    body = " ".join(["zz"] * 510)  # alone it fits (510 < 512); with its header it does not
    section = NewSection(0, "Capítulo 1", body, page_from=2, page_to=2)
    header = "Manual canario · Capítulo 1 · página 2"

    async with _client(_words_as_tokens) as client:
        fitted = await fit_sections(client, [section], title="Manual canario")

    assert len(fitted) >= 2
    assert all(len(f"{header}\n{s.body}".split()) < 512 for s in fitted)
    assert sum(len(s.body.split()) for s in fitted) == 510
    assert {(s.heading, s.page_from, s.page_to) for s in fitted} == {("Capítulo 1", 2, 2)}


async def test_fitting_keeps_what_traces_a_section() -> None:
    body = " ".join(["zz"] * 700)
    section = NewSection(0, "H", body, page_from=4, page_to=4, ocr_confidence=0.5, language="es")

    async with _client(_words_as_tokens) as client:
        fitted = await fit_sections(client, [section])

    assert len(fitted) >= 2
    assert {(s.page_from, s.page_to, s.ocr_confidence, s.language) for s in fitted} == {
        (4, 4, 0.5, "es")
    }


async def test_a_numeric_table_section_with_its_header_stays_under_the_window() -> None:
    """Counted with a model that reads two characters per token (the same fake, not Ollama)."""
    lines = [f"Fila {i:03d}; Medida: {i * 7919:07d}; Valor: {i * 104729:08d}" for i in range(40)]
    (body,) = split_body("\n".join(lines), TABLE_SECTION_MAX_CHARS, by_line=True, keep_rows=True)[
        :1
    ]
    assert TABLE_SECTION_MAX_CHARS - 100 < len(body) <= TABLE_SECTION_MAX_CHARS
    section = NewSection(0, "Hoja uno > Medidas", body)
    header = f"{_TITLE} · Hoja uno > Medidas"

    async with _client(_chars_as_tokens) as client:
        fitted = await fit_sections(client, [section], title=_TITLE, stored_format="xlsx")

    assert [s.body for s in fitted] == [body]
    assert math.ceil(len(f"{header}\n{body}") / 2) < 512


async def test_a_header_that_tips_a_table_section_over_the_window_cuts_its_rows() -> None:
    """The body alone is about 400 tokens; only the long heading takes it past 512."""
    lines = [f"Fila {i:03d}; Medida: {i * 7919:07d}; Valor: {i * 104729:08d}" for i in range(40)]
    (body,) = split_body("\n".join(lines), TABLE_SECTION_MAX_CHARS, by_line=True, keep_rows=True)[
        :1
    ]
    heading = "Hoja uno > " + " > ".join(["Subtabla de medidas"] * 14)  # about 280 characters
    header = f"{_TITLE} · {heading}"
    assert math.ceil(len(body) / 2) < 512 <= math.ceil(len(f"{header}\n{body}") / 2)

    async with _client(_chars_as_tokens) as client:
        fitted = await fit_sections(
            client, [NewSection(0, heading, body)], title=_TITLE, stored_format="xlsx"
        )

    assert len(fitted) == 2
    assert all(math.ceil(len(f"{header}\n{s.body}") / 2) < 512 for s in fitted)
    assert "\n\n".join(s.body for s in fitted) == body


async def test_a_table_is_cut_at_its_rows_and_a_long_row_at_its_cells() -> None:
    section = NewSection(0, "Hoja uno", f"{_LONG_ROW}\n\n{_SHORT_ROW}")

    async with _client(_chars_as_tokens) as client:
        fitted = await fit_sections(client, [section], title=_TITLE, stored_format="xlsx")

    *pieces, last = (s.body for s in fitted)
    assert last == _SHORT_ROW
    assert len(pieces) == 2
    assert all(piece.split("; ")[0] == _FIRST_CELL for piece in pieces)
    assert [cell for piece in pieces for cell in piece.split("; ")[1:]] == _CELLS


async def test_the_section_count_is_checked_again_after_fitting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sections = [
        NewSection(0, "Hoja uno", "Fila B; Col01: 1"),
        NewSection(1, "Hoja uno", _LONG_ROW),
        NewSection(2, "Hoja uno", "Fila C; Col01: 2"),
    ]
    monkeypatch.setattr(document_sections, "MAX_SECTIONS", 3)  # three fit it before fitting

    async with _client(_chars_as_tokens) as client:
        with pytest.raises(DocumentRefusedError, match="demasiado largo"):
            await fit_sections(client, sections, title=_TITLE, stored_format="xlsx")
        monkeypatch.setattr(document_sections, "MAX_SECTIONS", 4)
        assert len(await fit_sections(client, sections, title=_TITLE, stored_format="xlsx")) == 4


def test_the_pipeline_version_names_its_stages_and_the_embedding_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")
    version = document_store.current_pipeline_version()

    assert all(stage in version for stage in ("extractor", "chunker", "contextualizer"))
    assert "canary-embed" in version
    assert len(version) <= 200
    monkeypatch.setattr(settings, "embedding_model", "canary-embed-2")
    assert document_store.current_pipeline_version() != version


async def test_a_changed_version_lists_exactly_the_sources_to_re_embed(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    (current,) = await _store(
        owner,
        [NewSection(0, "", "zzuno")],
        sha="1" * 64,
        pipeline_version=document_store.current_pipeline_version(),
    )
    (old,) = await _store(
        owner, [NewSection(0, "", "zzdos")], sha="2" * 64, pipeline_version="extractor=old"
    )
    (legacy,) = await _store(
        owner,
        [NewSection(0, "", "zztres")],
        sha="3" * 64,
        pipeline_version=document_store.LEGACY_PIPELINE_VERSION,
    )
    current_id, old_id, legacy_id = [await _source_id(s) for s in (current, old, legacy)]

    assert await document_store.sources_with_other_pipeline() == [old_id, legacy_id]
    monkeypatch.setattr(settings, "embedding_model", "canary-embed-2")
    assert await document_store.sources_with_other_pipeline() == [current_id, old_id, legacy_id]


async def test_a_stage_only_change_is_listed_but_the_backfill_does_not_re_embed_it(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-embedding after a chunker or header change is the re-read of Plan 0093, not the backfill."""
    (section,) = await _store(
        owner,
        [NewSection(0, "", "zzuno")],
        pipeline_version=document_store.current_pipeline_version(),
    )
    async with _client(_words_as_tokens) as client:
        assert await backfill_sections(client) == 1
        monkeypatch.setattr(
            document_store,
            "_PIPELINE_STAGES",
            document_store._PIPELINE_STAGES.replace("header-v1", "header-v2"),
        )

        assert await document_store.sources_with_other_pipeline() == [await _source_id(section)]
        assert await backfill_sections(client) == 0


async def test_a_changed_model_is_re_embedded_by_the_backfill_and_never_compared(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _sections(owner, ["zzuno", "zzdos"])

    async with _client(_words_as_tokens) as client:
        assert await backfill_sections(client) == 2
        monkeypatch.setattr(settings, "embedding_model", "canary-embed-2")
        assert await document_store.count_sections_of_another_model(owner) == 2
        assert await backfill_sections(client) == 2

    assert await document_store.count_sections_of_another_model(owner) == 0
    assert await document_store.sections_without_vector(10) == []
