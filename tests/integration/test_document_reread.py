"""Reading again when the reader changes (Plan 0093 Task 10, ADR 0043 decision 9, D-23, D-24).

A real temporary database and documents folder (the queue tests' world), Ollama a ``MockTransport``.
Every name and text is an invented canary.
"""

from __future__ import annotations

from collections import namedtuple
from datetime import date
import hashlib
import json
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from server.memory import (
    document_jobs,
    document_originals,
    document_queue,
    document_queue_files,
    document_reread,
    document_store,
)
from server.memory.declarative import upsert_entity
from server.memory.document_index import backfill_sections
from server.memory.document_jobs import JobApproval, JobState, Lane
from server.memory.document_reread import (
    MAX_LIVE_REREADS,
    PENDING_VECTORS,
    complete_reembeds,
    parse_version,
    plan_rereads,
    prepare_reembeds,
    queue_rereads,
    sweep_copies,
)
from server.memory.document_store import NewSection, NewSource
from server.settings import settings
from server.timestamps import instant_text

from server import db
from tests.integration import test_document_queue as queue_tests
from tests.integration.test_document_queue import (
    _DAY,
    _NIGHT,
    _Fake,
    _row,
    _state,
    _tick,
    _use,
    _World,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration

#: The queue tests' world (a temporary database, an armed gate, a documents folder), shared here.
world = queue_tests.world

_VECTOR = [1.0] + [0.0] * 767
_TITLE = "Epicrisis canaria"
_PAGE = "zzreceta tibia del canario. zzhorno tibio del canario."
_THE_DAY = date(2026, 3, 3)
_DiskUsage = namedtuple("_DiskUsage", "total used free")


@pytest.fixture(autouse=True)
def _embedding_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")


@pytest.fixture
async def owner(world: _World, monkeypatch: pytest.MonkeyPatch) -> int:
    """A ready owner for the worker; the model that embeds never answers unless a test says so."""
    person = await upsert_entity(name="Canario", type="person")
    ready = AsyncMock(return_value=person)
    monkeypatch.setattr(document_queue.store, "get_ready_owner", ready)
    monkeypatch.setattr(document_queue, "get_ready_owner", ready)
    return person


def _client(calls: list[str] | None = None, *, refuse: str | None = None) -> httpx.AsyncClient:
    """An Ollama that embeds everything (and notes each text), except what contains *refuse*."""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = str(payload["input"])
        if calls is not None and payload.get("truncate") is False:
            calls.append(text)
        if refuse is not None and refuse in text and payload.get("truncate") is False:
            return httpx.Response(400, json={"error": "the input length exceeds the context"})
        return httpx.Response(200, json={"embeddings": [_VECTOR], "prompt_eval_count": 10})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _current() -> str:
    return document_store.current_pipeline_version()


def _with(old: str, new: str) -> str:
    """The current version with one stage's value replaced (a source read by an older reader)."""
    return _current().replace(old, new)


def _data(tag: str) -> bytes:
    return f"epicrisis canaria {tag}, texto del archivo".encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _source(
    owner: int,
    data: bytes,
    version: str,
    *,
    fmt: document_store.DocumentFormat = "txt",
    level: document_store.DocumentLevel = "normal",
    bodies: tuple[str, ...] = ("zzuno canario",),
    day: date | None = None,
) -> int:
    source = NewSource(
        owner_entity_id=owner,
        title=_TITLE,
        file_sha256=_sha(data),
        format=fmt,
        level=level,
        channel="admin_local",
        loaded_at=instant_text(_DAY),
        loaded_by_entity_id=None,
        pipeline_version=version,
        document_date=day,
    )
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn,
            source=source,
            sections=[NewSection(i, "", body) for i, body in enumerate(bodies)],
        )


def _keep(world: _World, data: bytes, suffix: str = ".txt") -> Path:
    """Keep *data* as an original under ``originals/``, as the store would have."""
    origin = world.root.parent / f"origen-{_sha(data)[:8]}{suffix}"
    origin.write_bytes(data)
    return document_originals.copy_original(world.root, origin, _sha(data)).path


async def _fetch(sql: str, *params: object) -> list[tuple[object, ...]]:
    cursor = await db.get_conn().execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return [tuple(row) for row in rows]


async def _version_of(source_id: int) -> str:
    rows = await _fetch("SELECT pipeline_version FROM document_sources WHERE id = ?", source_id)
    return str(rows[0][0])


async def _models_of(source_id: int) -> list[object]:
    rows = await _fetch(
        "SELECT embedding_model FROM document_sections WHERE source_id = ? ORDER BY position",
        source_id,
    )
    return [row[0] for row in rows]


def _header_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    """The contextualizer's rules change (a new header)."""
    monkeypatch.setattr(
        document_store,
        "_PIPELINE_STAGES",
        document_store._PIPELINE_STAGES.replace("header-v1", "header-v2"),
    )


# --- the version, stage by stage -----------------------------------------------------------------


def test_the_current_version_parses_into_its_four_stages_and_renders_back_the_same() -> None:
    stages = parse_version(_current())

    assert stages is not None
    assert stages.embedding == "canary-embed"
    assert stages.render() == _current()


@pytest.mark.parametrize(
    "version",
    [
        document_store.LEGACY_PIPELINE_VERSION,
        "",
        "extractor=pages-v2",
        "extractor=pages-v2;chunker=sections-v2;contextualizer=header-v1",
        "extractor=pages-v2;chunker=sections-v2;contextualizer=header-v1;embedding=a;color=red",
        "una cosa;otra cosa;una tercera;una cuarta",
    ],
)
def test_a_legacy_or_unreadable_version_has_no_stages(version: str) -> None:
    assert parse_version(version) is None


# --- the plan: what each source needs ------------------------------------------------------------


async def test_each_source_lands_in_exactly_one_list_by_the_stage_that_changed(
    world: _World, owner: int
) -> None:
    current = await _source(owner, _data("actual"), _current())
    context = await _source(owner, _data("contexto"), _with("header-v1", "header-v0"))
    model = await _source(owner, _data("modelo"), _with("canary-embed", "canary-old"))
    extractor = await _source(owner, _data("extractor"), _with("pages-v2", "pages-v1"))
    chunker = await _source(
        owner, _data("chunker"), _with("sections-v3", "sections-v2"), fmt="audio"
    )
    both = await _source(
        owner, _data("ambos"), _with("header-v1", "header-v0").replace("pages-v2", "pages-v1")
    )
    legacy = await _source(owner, _data("viejo"), document_store.LEGACY_PIPELINE_VERSION)
    for data in ("extractor", "ambos", "viejo"):
        _keep(world, _data(data))

    plan = await plan_rereads()

    assert plan.reembed == [context, model]
    assert plan.reread == [extractor, both, legacy]
    assert plan.without_original == [chunker]
    assert current not in {*plan.reembed, *plan.reread, *plan.without_original}


async def test_a_chunker_change_rereads_only_audio_and_video(world: _World, owner: int) -> None:
    """Plan 0094 P-4: the new cut is for recordings; every other source only moves its version."""
    old = _with("sections-v3", "sections-v2")
    pdf = await _source(owner, _data("papel"), old, fmt="pdf", bodies=("zzuno", "zzdos"))
    audio = await _source(owner, _data("nota"), old, fmt="audio")
    video = await _source(owner, _data("cinta"), old, fmt="video")
    for data in ("papel", "nota", "cinta"):
        _keep(world, _data(data))
    calls: list[str] = []
    async with _client(calls) as client:
        assert await backfill_sections(client) == 4
        calls.clear()

        plan = await plan_rereads()
        assert (plan.reembed, plan.reread, plan.without_original) == ([pdf], [audio, video], [])
        assert await prepare_reembeds() == 0  # its header did not change: no section is forgotten
        assert await backfill_sections(client) == 0
        assert await complete_reembeds() == 1

    assert calls == []
    assert await _version_of(pdf) == _current()
    assert await _models_of(pdf) == ["canary-embed", "canary-embed"]
    assert [await _version_of(audio), await _version_of(video)] == [old, old]


async def test_a_chunker_with_no_list_of_formats_rereads_every_format(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later chunker that names no formats is safe by default: every file is read again."""
    source = await _source(owner, _data("otro"), _current(), fmt="pdf")
    _keep(world, _data("otro"))
    monkeypatch.setattr(
        document_store,
        "_PIPELINE_STAGES",
        document_store._PIPELINE_STAGES.replace("sections-v3", "sections-v9"),
    )

    plan = await plan_rereads()

    assert (plan.reembed, plan.reread) == ([], [source])


async def test_a_source_that_needs_the_reader_again_but_has_no_file_to_come_from_is_not_listed(
    world: _World, owner: int
) -> None:
    """A camera capture was never a file: nobody can drop it again."""
    await _source(owner, _data("camara"), _with("pages-v2", "pages-v1"), fmt="camera")

    plan = await plan_rereads()

    assert (plan.reembed, plan.reread, plan.without_original) == ([], [], [])


async def test_a_source_already_being_read_again_is_in_no_list_but_one_whose_file_never_came_is(
    world: _World, owner: int
) -> None:
    waiting = await _source(owner, _data("espera"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("espera"))
    dropped = await _source(owner, _data("soltado"), document_store.LEGACY_PIPELINE_VERSION)
    never = await _source(owner, _data("nunca"), document_store.LEGACY_PIPELINE_VERSION)
    assert await queue_rereads() == 1  # only `waiting` has an original to be copied
    # The owner drops the file of `dropped` in the inbox: the intake makes its job (Task 2).
    async with db.transaction() as conn:
        await document_jobs.insert_job(
            conn,
            document_jobs.NewJob(
                file_sha256=_sha(_data("soltado")),
                file_name="informe.txt",
                format="txt",
                lane=Lane.LIGHT,
                suggested_level="normal",
                units_total=0,
                replaces_source_id=dropped,
            ),
        )

    plan = await plan_rereads()

    assert plan.reread == []
    assert plan.without_original == [never]
    assert waiting not in plan.without_original


async def test_a_re_read_the_owner_cancelled_or_the_worker_refused_is_not_planned_again(
    world: _World, owner: int
) -> None:
    await _source(owner, _data("cancelado"), document_store.LEGACY_PIPELINE_VERSION)
    await _source(owner, _data("rechazado"), document_store.LEGACY_PIPELINE_VERSION)
    for data in ("cancelado", "rechazado"):
        _keep(world, _data(data))
    assert await queue_rereads() == 2
    first, second = [job.id for job in await document_jobs.live_jobs()]
    await document_jobs.finish(first, JobState.CANCELLED)
    await document_jobs.finish(second, JobState.REFUSED, reason=document_jobs.ORIGINAL_CHANGED)

    plan = await plan_rereads()

    assert plan.reread == []  # the ended row keeps the hash and the state: that is the memory
    assert await queue_rereads() == 0


async def test_an_ended_re_read_blocks_only_the_pipeline_version_it_was_queued_for(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("viejo"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("viejo"))
    assert await queue_rereads() == 1
    (job,) = [job.id for job in await document_jobs.live_jobs()]
    await document_jobs.finish(job, JobState.CANCELLED)
    assert (await plan_rereads()).reread == []  # version A: the owner said no

    monkeypatch.setattr(
        document_store,
        "_PIPELINE_STAGES",
        document_store._PIPELINE_STAGES.replace("pages-v2", "pages-v3"),
    )

    assert (await plan_rereads()).reread == [source]  # version B: a new reader, a new question
    assert await queue_rereads() == 1


async def test_an_ended_job_with_no_recorded_version_never_blocks_a_re_read(
    world: _World, owner: int
) -> None:
    source = await _source(owner, _data("sin version"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("sin version"))
    async with db.transaction() as conn:
        job = await document_jobs.insert_job(
            conn,
            document_jobs.NewJob(
                file_sha256=_sha(_data("sin version")),
                file_name="informe.txt",
                format="txt",
                lane=Lane.LIGHT,
                suggested_level="normal",
                units_total=0,
                replaces_source_id=source,
            ),
        )
    await document_jobs.finish(job, JobState.CANCELLED)

    assert (await plan_rereads()).reread == [source]


# --- re-embedding in place -----------------------------------------------------------------------


async def test_a_new_header_re_embeds_the_sections_in_place_and_a_second_run_changes_nothing(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("a"), _current(), bodies=("zzuno", "zzdos"))
    calls: list[str] = []
    async with _client(calls) as client:
        assert await backfill_sections(client) == 2
        _header_v2(monkeypatch)
        assert (await plan_rereads()).reembed == [source]

        assert await prepare_reembeds() == 1

        marked = parse_version(await _version_of(source))
        assert marked is not None
        assert marked.contextualizer == "header-v2"
        assert marked.embedding == f"{PENDING_VECTORS}canary-embed"
        assert await _models_of(source) == [None, None]
        # The same model, so the same space: the search is not told to ignore the vectors.
        assert await document_store.count_sections_of_another_model(owner) == 0
        assert await complete_reembeds() == 0  # nothing re-embedded yet
        calls.clear()

        assert await backfill_sections(client) == 2
        assert await complete_reembeds() == 1

        assert await _version_of(source) == _current()
        assert await _models_of(source) == ["canary-embed", "canary-embed"]
        assert len(calls) == 2
        assert (await plan_rereads()).reembed == []
        calls.clear()

        assert await prepare_reembeds() == 0
        assert await backfill_sections(client) == 0
        assert await complete_reembeds() == 0
        assert calls == []
        assert await _version_of(source) == _current()


async def test_a_crash_midway_resumes_without_starting_over(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("b"), _current(), bodies=("zzuno", "zzdos", "zztres"))
    async with _client() as client:
        assert await backfill_sections(client) == 3
        _header_v2(monkeypatch)
        assert await prepare_reembeds() == 1
        assert await backfill_sections(client, limit=1) == 1  # the process stops here
        assert await complete_reembeds() == 0
        assert await _models_of(source) == ["canary-embed", None, None]

        assert await prepare_reembeds() == 0  # the one done is not marked again
        assert await _models_of(source) == ["canary-embed", None, None]
        assert await backfill_sections(client) == 2
        assert await complete_reembeds() == 1

    assert await _version_of(source) == _current()


async def test_a_new_model_is_never_compared_with_the_old_vectors_and_the_version_follows(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("c"), _current(), bodies=("zzuno", "zzdos"))
    async with _client() as client:
        assert await backfill_sections(client) == 2
        monkeypatch.setattr(settings, "embedding_model", "canary-embed-2")
        assert (await plan_rereads()).reembed == [source]

        assert await prepare_reembeds() == 0  # the sections carry the old model: the guard holds
        assert await document_store.count_sections_of_another_model(owner) == 2
        assert await complete_reembeds() == 0
        assert await backfill_sections(client) == 2
        assert await complete_reembeds() == 1

    assert await document_store.count_sections_of_another_model(owner) == 0
    assert await _version_of(source) == _current()


async def test_a_model_changed_during_a_re_embedding_never_mixes_two_spaces(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("mezcla"), _current(), bodies=("zzuno", "zzdos", "zztres"))
    async with _client() as client:
        await backfill_sections(client)
        _header_v2(monkeypatch)
        assert await prepare_reembeds() == 1
        assert await backfill_sections(client, limit=1) == 1
        monkeypatch.setattr(settings, "embedding_model", "canary-embed-2")
        await prepare_reembeds()
        assert await _models_of(source) == ["canary-embed"] * 3
        assert await backfill_sections(client, limit=1) == 1
        assert await document_store.count_sections_of_another_model(owner) == 2
        await backfill_sections(client)
        assert await complete_reembeds() == 1
    assert await _version_of(source) == _current()
    assert await document_store.count_sections_of_another_model(owner) == 0


async def test_a_second_header_change_during_a_re_embedding_starts_it_again(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("dos"), _current(), bodies=("zzuno", "zzdos"))
    async with _client() as client:
        await backfill_sections(client)
        _header_v2(monkeypatch)
        await prepare_reembeds()
        await backfill_sections(client, limit=1)
        monkeypatch.setattr(
            document_store,
            "_PIPELINE_STAGES",
            document_store._PIPELINE_STAGES.replace("header-v2", "header-v3"),
        )
        assert await prepare_reembeds() == 1
    assert await _models_of(source) == [None, None]


async def test_a_section_the_model_refuses_counts_as_done(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("d"), _current(), bodies=("zzuno", "zzlargo"))
    async with _client(refuse="zzlargo") as client:
        assert await backfill_sections(client) == 1
        _header_v2(monkeypatch)
        await prepare_reembeds()
        assert await backfill_sections(client) == 1
        assert await complete_reembeds() == 1

    assert await _version_of(source) == _current()


# --- a re-read from the kept original ------------------------------------------------------------


async def test_a_source_with_an_original_gets_a_heavy_job_that_reads_a_copy_and_keeps_the_original(
    world: _World, owner: int
) -> None:
    data = _data("e")
    source = await _source(owner, data, _with("pages-v2", "pages-v1"), level="sensitive", fmt="txt")
    kept = _keep(world, data)

    assert await queue_rereads() == 1

    (job,) = await document_jobs.live_jobs()
    assert (job.state, job.lane, job.replaces_source_id) == (JobState.QUEUED, Lane.HEAVY, source)
    assert (job.format, job.suggested_level, job.file_sha256) == ("txt", "sensitive", _sha(data))
    copy = world.root / "queue" / str(job.id) / "original-reread.txt"
    assert copy.read_bytes() == data
    assert kept.read_bytes() == data  # the original never moves
    assert not copy.samefile(kept)  # a copy, not a second name of the same file
    checked = document_queue_files.check_original(world.root, job, None)
    assert checked.path == copy  # the worker's own look accepts it
    assert [path.name for path in (world.root / "queue").iterdir()] == [str(job.id)]


async def test_at_most_one_live_re_read_per_source_however_often_it_is_asked(
    world: _World, owner: int
) -> None:
    await _source(owner, _data("f"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("f"))

    assert [await queue_rereads(), await queue_rereads()] == [1, 0]
    assert len(await document_jobs.live_jobs()) == 1


async def test_few_re_reads_are_queued_at_a_time_so_a_stage_bump_never_fills_the_disk(
    world: _World, owner: int
) -> None:
    total = MAX_LIVE_REREADS + 2
    for number in range(total):
        await _source(owner, _data(f"g{number}"), document_store.LEGACY_PIPELINE_VERSION)
        _keep(world, _data(f"g{number}"))

    assert await queue_rereads() == MAX_LIVE_REREADS
    assert await queue_rereads() == 0  # they still wait for the owner: no more copies
    assert len(await document_jobs.live_jobs()) == MAX_LIVE_REREADS
    assert (
        len((await plan_rereads()).reread) == total - MAX_LIVE_REREADS
    )  # the rest wait their turn


async def test_no_copy_is_made_when_the_disk_would_be_left_below_the_floor(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _source(owner, _data("h"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("h"))
    floor = settings.document_queue_min_free_mb * 1024 * 1024
    monkeypatch.setattr(
        "shutil.disk_usage", lambda _path: _DiskUsage(10 * floor, 9 * floor, floor - 1)
    )

    assert await queue_rereads() == 0
    assert await document_jobs.live_jobs() == []
    assert list((world.root / "queue").iterdir()) == []


async def test_a_copy_that_cannot_be_made_leaves_no_job_and_no_half_file(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _source(owner, _data("i"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("i"))

    def full_disk(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr("shutil.copyfileobj", full_disk)
        assert await queue_rereads() == 0
    assert await document_jobs.live_jobs() == []
    assert list((world.root / "queue").iterdir()) == []

    assert await queue_rereads() == 1  # our failure refused nothing: the next pass queues it


async def test_a_copy_that_cannot_be_placed_leaves_no_job_and_is_planned_again(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _source(owner, _data("lugar"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("lugar"))

    def full(*_args: object) -> None:
        raise OSError(28, "no space")

    with monkeypatch.context() as patched:
        patched.setattr(document_reread, "_place_copy", full)
        assert await queue_rereads() == 0
    assert await _fetch("SELECT id FROM document_jobs") == []
    assert (await plan_rereads()).reread == [source]
    assert await queue_rereads() == 1


def _link_folder(link: Path, target: Path) -> None:
    """Make *link* a folder link (a junction on Windows, a symbolic link elsewhere); skip if not."""
    if sys.platform == "win32":
        made = subprocess.run(  # noqa: S603 - fixed arguments, canary paths of a temporary folder
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if made.returncode != 0:
            pytest.skip("this system does not let the test create a junction")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this machine may not make symbolic links")


async def test_the_temporary_copy_is_made_with_an_exclusive_open(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What took the temporary's name between the discard and the copy is never written through."""
    data = _data("exclusivo")
    kept = _keep(world, data)
    planted = world.root / "queue" / f".reread-{_sha(data)}"
    planted.write_bytes(b"canario ajeno")
    monkeypatch.setattr(document_reread.files, "discard_staged", lambda *_args: True)  # the gap

    with pytest.raises(FileExistsError):
        document_reread._copy_beside_the_queue(kept, _sha(data))

    assert planted.read_bytes() == b"canario ajeno"


async def test_a_job_folder_that_becomes_a_link_after_the_check_is_never_written_into(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The folder is looked at again after its ``mkdir``, as the intake does (H-3)."""
    outside = tmp_path / "ajeno"
    outside.mkdir()
    folder = world.root / "queue" / "7"
    temporary = world.root / "queue" / ".reread-canario"
    temporary.write_bytes(b"canario")
    checked = document_reread.files.plain_dir_or_absent

    def check_then_swap(path: Path) -> bool:
        found = checked(path)
        if path == folder:  # the swap in the gap between the check and the mkdir
            _link_folder(folder, outside)
        return found

    monkeypatch.setattr(document_reread.files, "plain_dir_or_absent", check_then_swap)

    with pytest.raises(OSError, match=r"."):
        document_reread._place_copy(temporary, 7, ".txt")

    assert list(outside.iterdir()) == []


async def test_the_copies_a_crash_left_are_swept_and_the_owners_files_are_not(
    world: _World, owner: int
) -> None:
    await _source(owner, _data("viva"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("viva"))
    assert await queue_rereads() == 1
    queue = settings.documents_dir / document_queue_files.QUEUE_DIR
    (live,) = await _fetch("SELECT id FROM document_jobs")
    (queue / ".reread-abc").write_bytes(b"canario")  # a crash while copying
    (queue / "900").mkdir()  # a crash between the placing and the commit
    (queue / "900" / "original-reread.txt").write_bytes(b"canario")
    (queue / "901").mkdir()  # a file the owner left, whose row an older backup does not hold
    (queue / "901" / "original.txt").write_bytes(b"canario")
    assert await sweep_copies() == 2
    assert sorted(entry.name for entry in queue.iterdir()) == sorted([str(live[0]), "901"])
    assert await sweep_copies() == 0


async def test_the_repair_at_start_up_sweeps_the_copies(world: _World, owner: int) -> None:
    queue = settings.documents_dir / document_queue_files.QUEUE_DIR
    queue.mkdir(parents=True, exist_ok=True)
    (queue / ".reread-abc").write_bytes(b"canario")
    await document_queue.store.repair_stored(document_queue._HOST)
    assert not (queue / ".reread-abc").exists()


async def test_a_kept_file_that_no_longer_holds_its_hash_is_never_queued(
    world: _World, owner: int
) -> None:
    await _source(owner, _data("j"), document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, _data("j")).write_bytes(b"other bytes")

    assert await queue_rereads() == 0
    assert await document_jobs.live_jobs() == []
    assert list((world.root / "queue").iterdir()) == []


# --- the worker plans at start-up and then rarely -------------------------------------------------


async def test_the_worker_plans_the_re_reads_at_its_first_tick_and_then_only_now_and_then(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued = AsyncMock(return_value=0)
    monkeypatch.setattr(document_queue, "queue_rereads", queued)

    await _tick(world, _DAY, 3)
    assert queued.await_count == 1

    later = _DAY + document_queue.REREAD_PLAN_EVERY
    await _tick(world, later)
    assert queued.await_count == 2


async def test_an_error_while_planning_never_stops_the_tick(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_queue, "queue_rereads", AsyncMock(side_effect=RuntimeError))
    _use(monkeypatch, _Fake(["pagina canaria aa."]))
    job_id = await queue_tests._queue_job(world)

    await _tick(world, _DAY)

    assert (await _row(job_id))[0] == "read"


# --- the whole way: re-read, approval, replacement ------------------------------------------------


async def test_an_approved_re_read_replaces_the_old_sections_and_keeps_title_level_and_date(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data("k")
    old = await _source(
        owner,
        data,
        document_store.LEGACY_PIPELINE_VERSION,
        level="sensitive",
        bodies=("texto viejo canario",),
        day=_THE_DAY,
    )
    _keep(world, data)
    _use(monkeypatch, _Fake([_PAGE]))
    assert await queue_rereads() == 1
    (job,) = await document_jobs.live_jobs()

    await _tick(world, _NIGHT)  # the heavy lane reads inside its window
    assert await _state(job.id) == "read"
    # `docs review --rereads`: the title and the level of the source, the date typed or none.
    async with db.transaction() as conn:
        await document_jobs.approve(
            conn,
            job.id,
            JobApproval(title=_TITLE, level="sensitive", document_date=None),
        )
    await _tick(world, _NIGHT)

    ((new_id, title, level, day, version),) = await _fetch(
        "SELECT id, title, level, document_date, pipeline_version FROM document_sources"
    )
    assert new_id != old
    assert (title, level, day, version) == (_TITLE, "sensitive", "2026-03-03", _current())
    bodies = await _fetch("SELECT body FROM document_sections WHERE source_id = ?", new_id)
    assert [str(row[0]) for row in bodies] == [_PAGE]
    assert await _state(job.id) == "stored"
    assert _find(world, data).read_bytes() == data  # the original is kept for the next change
    assert not (world.root / "queue" / str(job.id)).exists()


async def test_a_re_read_run_twice_changes_nothing_the_second_time(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data("l")
    await _source(owner, data, document_store.LEGACY_PIPELINE_VERSION)
    _keep(world, data)
    _use(monkeypatch, _Fake([_PAGE]))
    assert await queue_rereads() == 1
    (job,) = await document_jobs.live_jobs()
    await _tick(world, _NIGHT)
    async with db.transaction() as conn:
        await document_jobs.approve(conn, job.id, JobApproval(title=_TITLE, level="normal"))
    await _tick(world, _NIGHT)
    before = await _fetch("SELECT id, pipeline_version, sections FROM document_sources")

    plan = await plan_rereads()
    assert (plan.reembed, plan.reread, plan.without_original) == ([], [], [])
    assert await queue_rereads() == 0
    await _tick(world, _NIGHT, 2)

    assert await _fetch("SELECT id, pipeline_version, sections FROM document_sources") == before
    assert await document_jobs.live_jobs() == []


async def test_a_re_read_whose_result_equals_what_is_stored_still_updates_the_version(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data("m")
    old_body = "zzreceta tibia del canario. zzhorno tibio del canario."
    await _source(
        owner, data, _with("pages-v2", "pages-v1"), bodies=(old_body,)
    )  # the same text the reader gives now
    _keep(world, data)
    _use(monkeypatch, _Fake([_PAGE]))
    assert await queue_rereads() == 1
    (job,) = await document_jobs.live_jobs()
    await _tick(world, _NIGHT)
    async with db.transaction() as conn:
        await document_jobs.approve(conn, job.id, JobApproval(title=_TITLE, level="normal"))

    await _tick(world, _NIGHT)

    ((version,),) = await _fetch("SELECT pipeline_version FROM document_sources")
    assert version == _current()
    assert (await plan_rereads()).reread == []


def _find(world: _World, data: bytes) -> Path:
    found = document_originals.find_kept(world.root, _sha(data))
    assert found is not None
    return found
