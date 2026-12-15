"""The inbox intake: a dropped file becomes a queued job, safely (Plan 0093 Task 2).

Canary files only: no real name, text or date. The database is a real temporary one, the inbox a
temporary folder, the idle gate a fresh armed one and the owner a fake that says who it is.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import errno
import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from server.idle_gate import IdleGate
from server.memory import (
    document_gate,
    document_inbox,
    document_inbox_files as files,
    document_inbox_jobs,
    document_jobs,
    document_store,
)
from server.memory.declarative import upsert_entity
from server.memory.document_jobs import DUPLICATE, Lane, NewJob
from server.settings import Settings, settings

from server import db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

_QUIET = timedelta(seconds=120)
_START = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
_NOW = _START + timedelta(hours=1)
_TEXT = b"epicrisis canaria, texto de la pagina uno"
_CANARY_STEM = "informe-canario"
_NORMAL = "normal"
_SENSITIVE = "sensitive"
_STAGING_PREFIX = ".staging-"


@dataclass(frozen=True)
class _World:
    """What a test needs: the documents folder, the owner and the gate."""

    root: Path
    owner: int
    gate: IdleGate


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    """A temporary database, a documents folder, an armed gate and a ready owner."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "inbox.db")
    root = tmp_path / "documents"
    monkeypatch.setattr(settings, "documents_dir", root)
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    owner = await upsert_entity(name="Canary Owner", type="person")
    gate = IdleGate(_QUIET)
    gate.started(_START)
    monkeypatch.setattr(document_inbox, "idle_gate", gate)
    monkeypatch.setattr(document_inbox, "get_ready_owner", AsyncMock(return_value=owner))
    for state, empty in (
        ("_seen", {}),
        ("_logged", set()),
        ("_skipped", {}),
        ("_pending", {}),
        ("_blocked", set()),
        ("_leftover_stuck", set()),
    ):
        monkeypatch.setattr(document_inbox, state, empty, raising=False)
    try:
        yield _World(root=root, owner=owner, gate=gate)
    finally:
        await db.close_db()
        db._conn = None


def _drop(world: _World, folder: str, name: str, data: bytes = _TEXT) -> Path:
    directory = world.root / "inbox" / folder
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(data)
    return path


async def _stable() -> int | None:
    """Two polls: the first sees the entries, the second may take one."""
    await document_inbox.intake_once(_NOW)
    return await document_inbox.intake_once(_NOW)


async def _rows() -> list[tuple[object, ...]]:
    cursor = await db.get_conn().execute(
        "SELECT id, state, refusal_reason, file_name, replaces_source_id, lane, suggested_level, "
        "file_sha256, format, units_total FROM document_jobs ORDER BY id"
    )
    rows = await cursor.fetchall()
    await cursor.close()
    return [tuple(row) for row in rows]


def _inbox_files(world: _World) -> list[Path]:
    return sorted(path for path in (world.root / "inbox").rglob("*") if path.is_file())


def _queue_entries(world: _World) -> list[Path]:
    return sorted((world.root / "queue").rglob("*"))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _store_source(
    world: _World, data: bytes, version: str, level: document_store.DocumentLevel = "normal"
) -> int:
    source = document_store.NewSource(
        owner_entity_id=world.owner,
        title="Informe canario",
        file_sha256=_sha(data),
        format="txt",
        level=level,
        channel="admin_local",
        loaded_at="2026-12-08T10:00:00.000000+00:00",
        loaded_by_entity_id=world.owner,
        pipeline_version=version,
    )
    sections = [document_store.NewSection(position=0, heading="", body=_TEXT.decode())]
    async with db.transaction() as conn:
        return await document_store.insert_source(conn, source=source, sections=sections)


# --- what is taken, and when -------------------------------------------------------------


async def test_the_folders_are_created_on_the_first_call(world: _World) -> None:
    assert await document_inbox.intake_once(_NOW) is None

    for folder in (("inbox", _NORMAL), ("inbox", _SENSITIVE), ("queue",)):
        assert world.root.joinpath(*folder).is_dir()


async def test_a_file_still_growing_between_two_polls_is_not_taken(world: _World) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    assert await document_inbox.intake_once(_NOW) is None

    with path.open("ab") as handle:
        handle.write(b" mas texto canario")
    assert await document_inbox.intake_once(_NOW) is None

    assert path.exists()
    assert await _rows() == []
    assert await document_inbox.intake_once(_NOW) is not None  # stable on the third poll


async def test_a_file_seen_for_the_first_time_is_only_recorded(world: _World) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await document_inbox.intake_once(_NOW) is None

    assert path.exists()
    assert await _rows() == []


@pytest.mark.parametrize("name", ["~$informe.docx", ".oculto", ".hidden.txt", "~$x.txt"])
async def test_lock_files_and_hidden_files_are_ignored(world: _World, name: str) -> None:
    path = _drop(world, _NORMAL, name)

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert path.exists()
    assert await _rows() == []


async def test_a_folder_and_a_subfolder_in_the_inbox_are_ignored(world: _World) -> None:
    inner = world.root / "inbox" / _NORMAL / "carpeta"
    inner.mkdir(parents=True)
    (inner / "adentro.txt").write_bytes(_TEXT)

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert (inner / "adentro.txt").exists()
    assert await _rows() == []


async def test_a_symbolic_link_in_the_inbox_is_ignored_and_its_target_is_untouched(
    world: _World, tmp_path: Path
) -> None:
    target = tmp_path / "ajeno.txt"
    target.write_bytes(_TEXT)
    directory = world.root / "inbox" / _NORMAL
    directory.mkdir(parents=True)
    link = directory / "enlace.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test create a symbolic link")

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert link.is_symlink()
    assert target.read_bytes() == _TEXT
    assert await _rows() == []


async def test_a_hard_link_in_the_inbox_is_ignored_and_the_other_name_is_untouched(
    world: _World, tmp_path: Path
) -> None:
    other = tmp_path / "ajeno.txt"
    other.write_bytes(_TEXT)
    directory = world.root / "inbox" / _NORMAL
    directory.mkdir(parents=True)
    os.link(other, directory / "duro.txt")

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert (directory / "duro.txt").exists()
    assert other.read_bytes() == _TEXT
    assert await _rows() == []


async def test_a_file_with_a_new_modification_time_is_not_taken_early(world: _World) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    stat = path.stat()

    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))  # same size, new mtime
    assert await document_inbox.intake_once(_NOW) is None


# --- what the intake makes ---------------------------------------------------------------


@pytest.mark.parametrize(
    "folder, name, data, lane, stored",
    [
        (_NORMAL, "uno.txt", _TEXT, Lane.LIGHT, "txt"),
        (_SENSITIVE, "dos.md", _TEXT, Lane.LIGHT, "md"),
        (_NORMAL, "tres.mp3", b"ID3" + b"\x00" * 64, Lane.HEAVY, "audio"),
    ],
)
async def test_a_stable_file_becomes_a_queued_job_in_its_own_folder(
    world: _World, folder: str, name: str, data: bytes, lane: Lane, stored: str
) -> None:
    _drop(world, folder, name, data)

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row == (job_id, "queued", None, name, None, lane.value, folder, _sha(data), stored, 0)
    suffix = Path(name).suffix
    assert _queue_entries(world) == [
        world.root / "queue" / str(job_id),
        world.root / "queue" / str(job_id) / f"original{suffix}",
    ]
    assert (world.root / "queue" / str(job_id) / f"original{suffix}").read_bytes() == data
    assert _inbox_files(world) == []


async def test_the_queued_file_never_carries_the_users_name_and_the_last_suffix_decides(
    world: _World,
) -> None:
    _drop(world, _NORMAL, "Informe.PDF.TXT")

    job_id = await _stable()

    assert job_id is not None
    queued = [path.name for path in _queue_entries(world)]
    assert queued == [str(job_id), "original.txt"]
    assert (await _rows())[0][8] == "txt"


async def test_one_file_is_taken_per_call_the_oldest_first(world: _World) -> None:
    base = 1_700_000_000_000_000_000
    for index, name in enumerate(("tercero.txt", "primero.txt", "segundo.txt")):
        path = _drop(world, _NORMAL, name, _TEXT + bytes([index]))
        order = {"primero.txt": 0, "segundo.txt": 1, "tercero.txt": 2}[name]
        os.utime(path, ns=(base + order, base + order))

    await document_inbox.intake_once(_NOW)
    first = await document_inbox.intake_once(_NOW)
    assert [row[3] for row in await _rows()] == ["primero.txt"]
    second = await document_inbox.intake_once(_NOW)

    assert first is not None
    assert second is not None
    assert [row[3] for row in await _rows()] == ["primero.txt", "segundo.txt"]
    assert len(_inbox_files(world)) == 1


# --- duplicates and re-reads -------------------------------------------------------------


async def test_a_hash_equal_to_a_stored_source_of_the_current_pipeline_is_a_duplicate(
    world: _World,
) -> None:
    await _store_source(world, _TEXT, document_store.current_pipeline_version())
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row[:3] == (job_id, "refused", DUPLICATE)
    assert row[3] is None  # a refused job keeps no file name
    assert _inbox_files(world) == []
    assert _queue_entries(world) == []


async def test_a_hash_equal_to_a_source_of_another_pipeline_makes_a_re_read_job(
    world: _World,
) -> None:
    source_id = await _store_source(world, _TEXT, "extractor=old")
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row[:3] == (job_id, "queued", None)
    assert row[4] == source_id
    assert (world.root / "queue" / str(job_id) / "original.txt").is_file()


async def test_a_hash_equal_to_a_live_job_is_refused_without_a_second_job(world: _World) -> None:
    new = NewJob(
        file_sha256=_sha(_TEXT),
        file_name="otro.txt",
        format="txt",
        lane=Lane.LIGHT,
        suggested_level="normal",
        units_total=0,
    )
    async with db.transaction() as conn:
        live = await document_jobs.insert_job(conn, new)
    folder = world.root / "queue" / str(live)
    folder.mkdir(parents=True)
    (folder / "original.txt").write_bytes(_TEXT)  # it has its file: a real duplicate
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert [row[0] for row in await _rows()] == [live]
    assert _inbox_files(world) == []
    assert _queue_entries(world) == [folder, folder / "original.txt"]


# --- what the gate refuses ---------------------------------------------------------------


async def test_a_file_the_gate_refuses_makes_a_refused_job_and_is_deleted(world: _World) -> None:
    _drop(world, _NORMAL, f"{_CANARY_STEM}.pdf", b"esto no es un pdf")

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row[:4] == (job_id, "refused", document_gate.NOT_WHAT_IT_SAYS, None)
    assert _inbox_files(world) == []
    assert _queue_entries(world) == []


_UNSUPPORTED_NAMES = [
    "programa.exe",
    "foto.heic",
    "cuentas.xls",
    "sin-extension",
    "informe.txt.exe",
]


def _intake_logs(caplog: pytest.LogCaptureFixture) -> list[tuple[object, object]]:
    """The ``(outcome, reason)`` of every ``document.intake`` line, in order."""
    return [
        (vars(r)["outcome"], vars(r)["reason"])
        for r in caplog.records
        if getattr(r, "event", None) == "document.intake"
    ]


async def test_a_file_with_no_format_rule_stays_untouched_is_logged_once_and_counted(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    paths = [_drop(world, _NORMAL, name, b"canary " + name.encode()) for name in _UNSUPPORTED_NAMES]
    before = [(path, path.stat().st_mtime_ns, path.read_bytes()) for path in paths]
    kept = _drop(world, _SENSITIVE, "hoja.xls")  # another folder, same rule: counted too

    for _ in range(5):
        assert await document_inbox.intake_once(_NOW) is None

    assert [(path, path.stat().st_mtime_ns, path.read_bytes()) for path in paths] == before
    assert kept.exists()
    assert await _rows() == []
    assert _queue_entries(world) == []
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(
        unsupported=len(_UNSUPPORTED_NAMES) + 1, too_big=0
    )
    assert _intake_logs(caplog) == [("ignored", "unsupported")] * (len(_UNSUPPORTED_NAMES) + 1)


async def test_the_ignored_count_leaves_out_locks_hidden_files_folders_and_the_supported(
    world: _World,
) -> None:
    none = document_inbox.IgnoredInInbox(unsupported=0, too_big=0)
    _drop(world, _NORMAL, "carta.txt")
    _drop(world, _NORMAL, "~$carta.docx")
    _drop(world, _NORMAL, ".oculto.exe")
    (world.root / "inbox" / _NORMAL / "carpeta.exe").mkdir()
    assert await document_inbox.ignored_in_inbox() == none  # no folder made by a count
    _drop(world, _SENSITIVE, "otro.exe")

    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(
        unsupported=1, too_big=0
    )
    assert (world.root / "queue").exists() is False


async def test_an_ignored_file_does_not_block_the_next_file(world: _World) -> None:
    _drop(world, _NORMAL, "aaa-primero.exe")
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is not None

    assert [row[3] for row in await _rows()] == [f"{_CANARY_STEM}.txt"]


async def test_t2_a_file_over_its_cap_is_not_moved_nor_hashed_and_is_counted_apart(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The size is read first (``lstat``): a file over its cap stays in the inbox, like an
    unsupported one, and no byte of it is read."""
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    rule = document_gate.rule_for(Path("grande.txt"))
    big = _drop(world, _NORMAL, "grande.txt", b"x" * (rule.max_bytes + 1))
    _drop(world, _SENSITIVE, "otro.exe")

    def never(path: Path) -> str:
        raise AssertionError("an over-cap file must not be read")

    monkeypatch.setattr(files, "sha256_of", never)

    for _ in range(4):
        assert await document_inbox.intake_once(_NOW) is None

    assert big.stat().st_size == rule.max_bytes + 1
    assert await _rows() == []
    assert _queue_entries(world) == []
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(
        unsupported=1, too_big=1
    )
    assert sorted(_intake_logs(caplog)) == [("ignored", "too_big"), ("ignored", "unsupported")]


# --- idle, owner, locked files -----------------------------------------------------------


async def test_nothing_happens_while_a_request_is_in_flight(world: _World) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    world.gate.request_started()

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None
    assert path.exists()
    assert await _rows() == []

    world.gate.request_finished()
    assert await _stable() is not None


async def test_nothing_happens_inside_the_quiet_period(world: _World) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    for _ in range(3):
        assert await document_inbox.intake_once(_START + timedelta(seconds=10)) is None

    assert path.exists()
    assert await _rows() == []


async def test_nothing_happens_while_a_conversation_is_open(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    monkeypatch.setattr(document_inbox, "has_open_record", AsyncMock(return_value=True))

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert path.exists()
    assert await _rows() == []


async def test_without_a_ready_owner_nothing_is_touched(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    monkeypatch.setattr(document_inbox, "get_ready_owner", AsyncMock(return_value=None))

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert path.exists()
    assert await _rows() == []
    assert _queue_entries(world) == []


async def test_a_file_another_process_holds_stays_and_is_taken_on_a_later_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    real = files.rename

    def locked(source: Path, target: Path) -> None:
        raise PermissionError("the file is open in another process")

    monkeypatch.setattr(files, "rename", locked)
    assert await _stable() is None
    assert path.read_bytes() == _TEXT
    assert await _rows() == []
    assert _queue_entries(world) == []

    monkeypatch.setattr(files, "rename", real)
    skipped = [await document_inbox.intake_once(_NOW) for _ in range(document_inbox._SKIP_TICKS)]
    assert skipped == [None] * document_inbox._SKIP_TICKS  # the failed file rests a few ticks
    assert await document_inbox.intake_once(_NOW) is not None


# --- threat model ------------------------------------------------------------------------


async def test_t1_an_entry_that_turns_into_a_hard_link_on_the_rename_is_refused_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The re-check on the renamed path catches what the first look could not: only the
    queue's entry is unlinked, the other name of the same bytes is never followed."""
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)

    def hard_link_instead(source: Path, target: Path) -> None:
        os.link(source, target)  # the same bytes now have two names

    monkeypatch.setattr(files, "rename", hard_link_instead)

    assert await document_inbox.intake_once(_NOW) is None

    assert path.read_bytes() == _TEXT
    assert await _rows() == []
    assert _queue_entries(world) == []


async def test_t2_every_blocking_call_runs_off_the_event_loop(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = threading.get_ident()
    seen: dict[str, int] = {}

    def spy(module: object, name: str) -> None:
        real = getattr(module, name)

        def wrapper(*args: object, **kwargs: object) -> object:
            seen[name] = threading.get_ident()
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)

    names = ("_scan", "rename", "hold", "sha256_of", "check_file", "_place")
    for module, name in (
        (document_inbox, "_scan"),
        (files, "rename"),
        (files, "hold"),
        (files, "sha256_of"),
        (document_inbox, "check_file"),
        (document_inbox, "_place"),
    ):
        spy(module, name)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is not None

    assert set(seen) == set(names)
    assert all(thread != main for thread in seen.values())


async def test_t4_a_hostile_name_with_marks_is_cleaned_in_the_job_row(world: _World) -> None:
    _drop(world, _NORMAL, "informe\u202e canario\x85.txt")

    assert await _stable() is not None

    assert (await _rows())[0][3] == "informe canario.txt"


async def test_t7_the_logs_carry_closed_fields_never_a_name_a_path_or_a_text(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _store_source(world, _TEXT + b"1", document_store.current_pipeline_version())
    _drop(world, _NORMAL, f"{_CANARY_STEM}-uno.txt")
    _drop(world, _NORMAL, f"{_CANARY_STEM}-dos.pdf", b"epicrisis canaria no es un pdf")
    _drop(world, _NORMAL, f"{_CANARY_STEM}-tres.txt", _TEXT + b"1")
    _drop(world, _NORMAL, f"{_CANARY_STEM}-cuatro.exe")
    for _ in range(6):
        await document_inbox.intake_once(_NOW)

    intake = [r for r in caplog.records if getattr(r, "event", None) == "document.intake"]
    everything = " ".join(
        record.getMessage() + repr(vars(record)) + str(record.exc_text) for record in caplog.records
    )
    assert {getattr(r, "outcome", None) for r in intake} >= {"queued", "refused"}
    assert all(hasattr(r, "job_id") and hasattr(r, "lane") and hasattr(r, "reason") for r in intake)
    for secret in (_CANARY_STEM, "epicrisis", str(world.root), world.root.parent.name):
        assert secret not in everything


# --- links, junctions and the folders themselves (T1, T5) ----------------------------------


def _junction(link: Path, target: Path) -> None:
    """Make a Windows junction (no privilege needed); skip the test where that is not possible."""
    if sys.platform != "win32":
        pytest.skip("a junction is a Windows reparse point")
    result = subprocess.run(  # noqa: S603 - fixed arguments, canary paths of a temporary folder
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("this system does not let the test create a junction")


def _victim(base: Path) -> Path:
    """A folder the intake must never touch: files it would move or delete, and subfolders."""
    victim = base / "ajena"
    for folder in (victim, victim / _NORMAL, victim / _SENSITIVE):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mis-notas.txt").write_bytes(_TEXT)
        (folder / "foto.pdf").write_bytes(b"esto no es un pdf")
    (victim / f"{_STAGING_PREFIX}viejo.txt").write_bytes(_TEXT)
    return victim


def _snapshot(folder: Path) -> list[tuple[str, bytes]]:
    return sorted(
        (str(path.relative_to(folder)), path.read_bytes())
        for path in folder.rglob("*")
        if path.is_file()
    )


def test_c1_discard_removes_a_junction_without_following_it(tmp_path: Path) -> None:
    queue = tmp_path / "documents" / "queue"
    queue.mkdir(parents=True)
    victim = _victim(tmp_path)
    before = _snapshot(victim)
    _junction(queue / "5", victim)

    assert files.discard_job_folder(queue, queue / "5")

    assert not (queue / "5").is_junction()
    assert _snapshot(victim) == before


async def test_c1_a_junction_among_the_staging_leftovers_is_removed_alone(world: _World) -> None:
    queue = world.root / "queue"
    queue.mkdir(parents=True)
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    _junction(queue / f"{_STAGING_PREFIX}aaaa.txt", victim)

    assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert not (queue / f"{_STAGING_PREFIX}aaaa.txt").is_junction()


async def test_c1_a_file_swapped_for_a_junction_at_the_rename_deletes_nothing_else(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    await document_inbox.intake_once(_NOW)
    real = files.rename

    def swap_then_rename(source: Path, target: Path) -> None:
        source.unlink()
        _junction(source, victim)
        real(source, target)

    monkeypatch.setattr(files, "rename", swap_then_rename)

    assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert not path.exists()
    assert await _rows() == []
    assert _queue_entries(world) == []


@pytest.mark.parametrize(
    "folder", [("inbox",), ("inbox", _NORMAL), ("inbox", _SENSITIVE), ("queue",)]
)
async def test_i2_a_junction_in_place_of_a_fixed_folder_makes_the_tick_do_nothing(
    world: _World, caplog: pytest.LogCaptureFixture, folder: tuple[str, ...]
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    for fixed in (("inbox", _NORMAL), ("inbox", _SENSITIVE), ("queue",)):
        world.root.joinpath(*fixed).mkdir(parents=True, exist_ok=True)
    kept = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt") if folder != ("inbox", _NORMAL) else None
    target = world.root.joinpath(*folder)
    if kept is not None and folder == ("inbox",):
        kept.unlink()
    for child in sorted(target.rglob("*"), reverse=True):
        child.rmdir() if child.is_dir() else child.unlink()
    target.rmdir()
    _junction(target, victim)

    for _ in range(4):
        assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert await _rows() == []
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0)
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


# --- a writer that keeps a handle which allows rename and delete (T3) ---------------------

_SHARE_ALL = 7
_GENERIC_READ = 0x80000000
_READ_WRITE = 0xC0000000
_OPEN_EXISTING = 3
_NORMAL_FILE = 0x80
_WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")


def _hold(path: Path, access: int) -> int:
    """Open *path* as a tool that allows rename and delete does, and keep the handle."""
    assert sys.platform == "win32"  # the type checkers then know the Win32 names
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        str(path), access, _SHARE_ALL, None, _OPEN_EXISTING, _NORMAL_FILE, None
    )
    assert handle not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
    return int(handle)


def _release(handle: int) -> None:
    assert sys.platform == "win32"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle(handle)


def _staged(world: _World) -> list[Path]:
    return sorted((world.root / "queue").glob(f"{_STAGING_PREFIX}*"))


@_WINDOWS_ONLY
async def test_i1_a_file_still_held_after_the_rename_waits_staged_and_is_taken_when_released(
    world: _World,
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    handle = _hold(path, _READ_WRITE)
    try:
        await document_inbox.intake_once(_NOW)
        assert await document_inbox.intake_once(_NOW) is None  # renamed, but still held
        assert _inbox_files(world) == []
        assert len(_staged(world)) == 1
        assert await document_inbox.intake_once(_NOW) is None  # still held, kept staged
        assert len(_staged(world)) == 1
        assert await _rows() == []
    finally:
        _release(handle)

    job_id = await document_inbox.intake_once(_NOW)

    assert job_id is not None
    assert _staged(world) == []
    assert (world.root / "queue" / str(job_id) / "original.txt").read_bytes() == _TEXT
    assert (await _rows())[0][3] == f"{_CANARY_STEM}.txt"


# --- one stuck file does not block the others (I-1, I-3) ----------------------------------


async def test_a_file_that_cannot_be_renamed_does_not_block_the_next_one(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    monkeypatch.setattr(document_inbox, "_SKIP_TICKS", 2)
    base = 1_700_000_000_000_000_000
    older = _drop(world, _NORMAL, "aaa-bloqueado.txt", b"uno")
    newer = _drop(world, _NORMAL, "bbb-libre.txt", b"dos")
    os.utime(older, ns=(base, base))
    os.utime(newer, ns=(base + 1, base + 1))
    real = files.rename
    attempts: list[str] = []

    def picky(source: Path, target: Path) -> None:
        attempts.append(source.name)
        if source.name.startswith("aaa"):
            raise PermissionError("held by another process")
        real(source, target)

    monkeypatch.setattr(files, "rename", picky)

    await document_inbox.intake_once(_NOW)
    job_id = await document_inbox.intake_once(_NOW)  # the older one fails, the newer is taken

    assert job_id is not None
    assert [row[3] for row in await _rows()] == ["bbb-libre.txt"]
    assert older.exists()
    assert attempts == ["aaa-bloqueado.txt", "bbb-libre.txt"]
    for _ in range(2):
        await document_inbox.intake_once(_NOW)  # skipped for the two ticks of the setting
    assert attempts.count("aaa-bloqueado.txt") == 1
    await document_inbox.intake_once(_NOW)  # the skip is over: tried again
    assert attempts.count("aaa-bloqueado.txt") == 2
    assert _intake_logs(caplog).count(("ignored", "in_use")) == 1


# --- what the gate raises, and what a re-read keeps ---------------------------------------


def _crafted_docx(path: Path) -> Path:
    """A ZIP whose members claim UTF-8 names and one name is not UTF-8 (the reviewers' probe)."""
    import struct  # noqa: PLC0415 - only this probe builds raw ZIP bytes
    import zipfile  # noqa: PLC0415 - as above

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "x")
    data = bytearray(path.read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = data.find(signature)
        struct.pack_into(
            "<H", data, at + offset, struct.unpack_from("<H", data, at + offset)[0] | 0x800
        )
    name = b"[Content_Types].xml"
    at = data.find(name)
    while at != -1:
        data[at] = 0xFF
        at = data.find(name, at + 1)
    path.write_bytes(bytes(data))
    return path


async def test_i4_a_crafted_office_file_is_a_refused_job_not_an_exception(world: _World) -> None:
    directory = world.root / "inbox" / _NORMAL
    directory.mkdir(parents=True)
    _crafted_docx(directory / f"{_CANARY_STEM}.docx")

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row[:4] == (job_id, "refused", document_gate.OFFICE_NOT_SAFE, None)
    assert _inbox_files(world) == []
    assert _queue_entries(world) == []


@pytest.mark.parametrize("stored_level, folder", [("sensitive", _NORMAL), ("normal", _SENSITIVE)])
async def test_a_re_read_job_suggests_the_level_the_source_is_stored_at(
    world: _World, stored_level: document_store.DocumentLevel, folder: str
) -> None:
    source_id = await _store_source(world, _TEXT, "extractor=old", stored_level)
    _drop(world, folder, f"{_CANARY_STEM}.txt")

    job_id = await _stable()

    assert job_id is not None
    [row] = await _rows()
    assert row[4] == source_id
    assert row[6] == stored_level


# --- leftovers (M-1, M-8) ----------------------------------------------------------------


# --- round 4: the intake never deletes the owner's only copy because of its own doubt ------


@_WINDOWS_ONLY
async def test_n1_a_file_held_for_every_try_goes_back_to_the_inbox_and_is_skipped(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    monkeypatch.setattr(document_inbox, "_EXCLUSIVE_TRIES", 2)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    handle = _hold(path, _READ_WRITE)
    try:
        await document_inbox.intake_once(_NOW)
        assert await document_inbox.intake_once(_NOW) is None  # try 1: staged, held
        assert len(_staged(world)) == 1
        assert await document_inbox.intake_once(_NOW) is None  # try 2: held, given back

        assert _staged(world) == []
        assert _inbox_files(world) == [path]
        assert path.read_bytes() == _TEXT
        assert await _rows() == []
    finally:
        _release(handle)

    job_id = None
    for _ in range(document_inbox._SKIP_TICKS + 4):
        job_id = await document_inbox.intake_once(_NOW)
        if job_id is not None:
            break

    assert job_id is not None  # retried at the skip cadence and taken once nobody holds it
    assert _intake_logs(caplog) == [("ignored", "in_use"), ("queued", None)]


@_WINDOWS_ONLY
async def test_n1_when_the_inbox_name_is_taken_the_held_file_stays_staged_and_is_never_deleted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_inbox, "_EXCLUSIVE_TRIES", 2)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    handle = _hold(path, _READ_WRITE)
    try:
        await document_inbox.intake_once(_NOW)
        assert await document_inbox.intake_once(_NOW) is None  # staged, try 1
        path.mkdir()  # the owner's folder now has something at that name
        for _ in range(4):
            assert await document_inbox.intake_once(_NOW) is None
        [kept] = _staged(world)
        assert kept.read_bytes() == _TEXT
    finally:
        _release(handle)

    job_id = await document_inbox.intake_once(_NOW)

    assert job_id is not None
    assert (world.root / "queue" / str(job_id) / "original.txt").read_bytes() == _TEXT


async def test_n4_an_unexpected_gate_error_restores_the_file_and_skips_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    calls: list[Path] = []

    def boom(path: Path, rule: document_gate.FormatRule) -> None:
        calls.append(path)
        raise RuntimeError(f"explosion with {path}")

    monkeypatch.setattr(document_inbox, "check_file", boom)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT  # back in the inbox, not deleted
    assert _queue_entries(world) == []
    assert await _rows() == []
    records = [vars(r) for r in caplog.records if getattr(r, "event", None) == "document.intake"]
    assert [(r["outcome"], r["reason"], r["error"]) for r in records] == [
        ("ignored", "check_failed", "RuntimeError")
    ]
    assert "explosion" not in " ".join(record.getMessage() for record in caplog.records)
    for _ in range(3):
        await document_inbox.intake_once(_NOW)  # skipped: the gate is not asked again
    assert len(calls) == 1


async def test_n4_an_unexpected_error_while_hashing_restores_the_file_and_skips_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")

    def boom(path: Path) -> str:
        raise RuntimeError("explosion")

    monkeypatch.setattr(files, "sha256_of", boom)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None  # no exception leaves the tick

    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []
    assert await _rows() == []
    errors = [
        vars(r)["error"] for r in caplog.records if getattr(r, "event", None) == "document.intake"
    ]
    assert errors == ["RuntimeError"]


async def test_r1_a_file_replaced_at_the_rename_goes_back_and_is_logged_swapped(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    real = files.rename

    def replace_then_rename(source: Path, target: Path) -> None:
        other = world.root.parent / "reemplazo.txt"
        other.write_bytes(b"replacement canary")
        os.replace(other, source)  # a different file now has the scanned name
        real(source, target)

    monkeypatch.setattr(files, "rename", replace_then_rename)

    assert await document_inbox.intake_once(_NOW) is None

    assert path.read_bytes() == b"replacement canary"  # put back where it came from
    assert _queue_entries(world) == []
    assert await _rows() == []
    assert _intake_logs(caplog) == [("refused", "swapped")]


async def test_r1_a_folder_swapped_for_a_junction_after_the_check_gives_the_victim_file_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    _drop(world, _NORMAL, "mis-notas.txt")  # the decoy has the victim file's name
    before = _snapshot(victim)
    await document_inbox.intake_once(_NOW)
    real = files.rename
    normal = world.root / "inbox" / _NORMAL

    def swap_folder_then_rename(source: Path, target: Path) -> None:
        normal.rename(normal.with_name("normal-real"))
        _junction(normal, victim / _NORMAL)
        real(source, target)  # the name now resolves into the victim's folder

    monkeypatch.setattr(files, "rename", swap_folder_then_rename)

    assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before  # the file went back to where it came from
    assert _queue_entries(world) == []
    assert await _rows() == []
    assert _intake_logs(caplog) == [("refused", "swapped")]


async def test_r1_a_folder_swapped_before_the_rename_moves_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    _drop(world, _NORMAL, "mis-notas.txt")
    before = _snapshot(victim)
    await document_inbox.intake_once(_NOW)
    real_stage = document_inbox._stage
    normal = world.root / "inbox" / _NORMAL

    def swap_then_stage(
        root: Path, entry: document_inbox._Entry, resume: Path | None
    ) -> document_inbox._Staged:
        normal.rename(normal.with_name("normal-real"))
        _junction(normal, victim / _NORMAL)
        return real_stage(root, entry, resume)

    monkeypatch.setattr(document_inbox, "_stage", swap_then_stage)

    assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert _queue_entries(world) == []
    assert await _rows() == []
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


@_WINDOWS_ONLY
async def test_r3_the_file_is_held_against_writers_and_deleters_until_the_job_is_placed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_check = document_inbox.check_file
    refused: dict[str, bool] = {}

    def probing(path: Path, rule: document_gate.FormatRule) -> None:
        for name, action in (
            ("write", lambda: path.open("ab").close()),
            ("rename", lambda: path.rename(path.with_name("otro.txt"))),
            ("delete", path.unlink),
        ):
            try:
                action()
            except PermissionError:
                refused[name] = True
        real_check(path, rule)

    monkeypatch.setattr(document_inbox, "check_file", probing)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    job_id = await _stable()

    assert refused == {"write": True, "rename": True, "delete": True}
    assert job_id is not None  # and the hold was closed before the move into the job folder
    assert (world.root / "queue" / str(job_id) / "original.txt").read_bytes() == _TEXT


@_WINDOWS_ONLY
async def test_r3_a_reader_that_cannot_change_the_file_does_not_block_the_intake(
    world: _World,
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    handle = _hold(path, _GENERIC_READ)
    try:
        job_id = await _stable()
    finally:
        _release(handle)

    assert job_id is not None


async def test_m_r1_a_file_that_grows_over_its_cap_after_the_scan_goes_back_unhashed(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    rule = document_gate.rule_for(Path("grande.txt"))
    path = _drop(world, _NORMAL, "grande.txt")
    await document_inbox.intake_once(_NOW)
    real = files.rename

    def grow_then_rename(source: Path, target: Path) -> None:
        with source.open("r+b") as handle:
            handle.truncate(rule.max_bytes + 1)
        real(source, target)

    def never(path: Path) -> str:
        raise AssertionError("an over-cap file must not be hashed")

    monkeypatch.setattr(files, "rename", grow_then_rename)
    monkeypatch.setattr(files, "sha256_of", never)

    assert await document_inbox.intake_once(_NOW) is None

    assert path.stat().st_size == rule.max_bytes + 1  # back in the inbox
    assert _queue_entries(world) == []
    assert await _rows() == []
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 1)
    assert _intake_logs(caplog) == [("ignored", "too_big")]


async def test_m_r2_a_hold_error_that_is_not_a_sharing_violation_restores_the_file(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")

    def denied(path: Path) -> object:
        raise OSError(errno.EACCES, f"denied {path}")

    monkeypatch.setattr(files, "hold", denied)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []
    assert await _rows() == []
    records = [vars(r) for r in caplog.records if getattr(r, "event", None) == "document.intake"]
    assert [(r["outcome"], r["reason"], r["errno"]) for r in records] == [
        ("ignored", "check_failed", errno.EACCES)
    ]
    assert "denied" not in " ".join(record.getMessage() for record in caplog.records)


async def test_m_r4_the_documents_folder_itself_must_be_a_real_folder(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    _junction(world.root, victim)

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert not (victim / "inbox").exists()  # nothing was made through the junction
    assert not (victim / "queue").exists()
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0)
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


async def test_m7_a_job_inserted_but_never_placed_does_not_crash_the_next_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_place = document_inbox._place

    def crash(root: Path, staged: Path, job_id: int) -> None:
        raise RuntimeError("the process died between the insert and the move")

    monkeypatch.setattr(document_inbox, "_place", crash)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    with pytest.raises(RuntimeError, match="died"):
        await document_inbox.intake_once(_NOW)
    [row] = await _rows()
    assert row[1] == "queued"
    assert not (world.root / "queue" / str(row[0])).exists()
    monkeypatch.setattr(document_inbox, "_place", real_place)

    assert await document_inbox.intake_once(_NOW) is None  # the new tick sweeps the leftover

    assert _staged(world) == []  # given back to the owner, not deleted
    assert len(list((world.root / "inbox" / _SENSITIVE).iterdir())) == 1
    assert (await _rows())[0][1] == "queued"  # Task 5 refuses a queued job with no file


async def _insert_orphan(world: _World) -> int:
    """A queued job for the canary bytes whose file never reached ``queue/<id>/``."""
    job = NewJob(
        file_sha256=_sha(_TEXT),
        file_name=f"{_CANARY_STEM}.txt",
        format="txt",
        lane=Lane.LIGHT,
        suggested_level="normal",
        units_total=0,
        replaces_source_id=None,
    )
    async with db.transaction() as conn:
        return await document_jobs.insert_job(conn, job)


async def test_a_crash_between_the_insert_and_the_move_ends_with_the_job_adopting_the_file(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The whole crash story: insert, crash, restart, sweep gives the file back, a tick adopts it."""
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    real_place = document_inbox._place

    def crash(root: Path, staged: Path, job_id: int) -> None:
        raise RuntimeError("the process died between the insert and the move")

    monkeypatch.setattr(document_inbox, "_place", crash)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    with pytest.raises(RuntimeError, match="died"):
        await document_inbox.intake_once(_NOW)
    [orphan] = await _rows()
    assert orphan[1] == "queued"
    assert not (world.root / "queue" / str(orphan[0])).exists()

    monkeypatch.setattr(document_inbox, "_place", real_place)
    for state, empty in (
        ("_seen", {}),
        ("_logged", set()),
        ("_skipped", {}),
        ("_pending", {}),
        ("_blocked", set()),
        ("_leftover_stuck", set()),
    ):
        monkeypatch.setattr(document_inbox, state, empty)  # a restarted process remembers nothing
    caplog.clear()

    assert await document_inbox.intake_once(_NOW) is None  # the sweep gives the bytes back
    [recovered] = (world.root / "inbox" / _SENSITIVE).iterdir()
    assert recovered.name.startswith("recuperado-")
    job_id = None
    for _ in range(3):
        job_id = await document_inbox.intake_once(_NOW)
        if job_id is not None:
            break

    assert job_id == orphan[0]  # the same job, no new row
    assert await _rows() == [orphan]
    assert (world.root / "queue" / str(job_id) / "original.txt").read_bytes() == _TEXT
    assert _inbox_files(world) == []
    assert _staged(world) == []
    assert _intake_logs(caplog) == [("ignored", "leftover_restored"), ("adopted", None)]


async def test_a_live_job_with_an_empty_folder_adopts_the_same_bytes_too(world: _World) -> None:
    orphan_id = await _insert_orphan(world)
    (world.root / "queue" / str(orphan_id)).mkdir(parents=True)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    job_id = await _stable()

    assert job_id == orphan_id
    assert (world.root / "queue" / str(job_id) / "original.txt").read_bytes() == _TEXT
    assert len(await _rows()) == 1


async def test_a_live_job_whose_original_is_present_still_refuses_the_same_bytes_as_a_duplicate(
    world: _World,
) -> None:
    first = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    job_id = await _stable()
    assert job_id is not None
    assert not first.exists()
    kept = world.root / "queue" / str(job_id) / "original.txt"
    assert kept.read_bytes() == _TEXT
    _drop(world, _NORMAL, "otra-copia.txt")

    assert await _stable() is None  # refused as a duplicate and deleted: the original is there

    assert [row[0] for row in await _rows()] == [job_id]
    assert kept.read_bytes() == _TEXT
    assert _inbox_files(world) == []


async def test_h2_bytes_the_gate_refuses_never_end_an_orphan_job(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    orphan_id = await _insert_orphan(world)

    def refuse(path: Path, rule: document_gate.FormatRule) -> None:
        raise document_gate.DocumentRefusedError(document_gate.NOT_WHAT_IT_SAYS)

    monkeypatch.setattr(document_inbox, "check_file", refuse)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None  # handled like any refused file that a live job already holds

    [row] = await _rows()
    assert row[:3] == (orphan_id, "queued", None)  # the orphan is untouched
    assert _inbox_files(world) == []
    assert _queue_entries(world) == []
    assert _intake_logs(caplog) == [("refused", DUPLICATE)]


async def test_h2_bytes_already_stored_for_this_pipeline_never_adopt_either(
    world: _World,
) -> None:
    orphan_id = await _insert_orphan(world)
    await _store_source(world, _TEXT, document_store.current_pipeline_version())
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    [row] = await _rows()
    assert row[:3] == (orphan_id, "queued", None)
    assert _inbox_files(world) == []
    assert _queue_entries(world) == []


async def test_h3_a_job_folder_that_is_a_file_gives_an_adopted_file_back(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    orphan_id = await _insert_orphan(world)
    (world.root / "queue").mkdir(parents=True)
    squatter = world.root / "queue" / str(orphan_id)
    squatter.write_bytes(b"not a folder")
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT  # given back, never written through
    assert squatter.read_bytes() == b"not a folder"  # an adopted job's entry is not ours to remove
    assert [row[1] for row in await _rows()] == ["queued"]
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


async def test_h3_a_junction_as_the_job_folder_of_a_new_job_is_never_written_through(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    (world.root / "queue").mkdir(parents=True)
    _junction(world.root / "queue" / "1", victim)  # the id the next job will get
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT
    assert _snapshot(victim) == before
    [row] = await _rows()
    assert row[:3] == (1, "cancelled", None)
    assert not (world.root / "queue" / "1").exists()  # removed as an entry (H-4)
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


async def test_h3_a_file_as_the_job_folder_of_a_new_job_gives_the_file_back(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    (world.root / "queue").mkdir(parents=True)
    (world.root / "queue" / "1").write_bytes(b"not a folder")
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT
    assert [row[:3] for row in await _rows()] == [(1, "cancelled", None)]
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]


async def test_h4_a_cancelled_job_leaves_no_empty_folder_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(folder: Path, staged: Path) -> None:
        raise OSError(errno.EIO, "disk error", str(staged))

    monkeypatch.setattr(document_inbox, "_move_in", broken)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert [row[:3] for row in await _rows()] == [(1, "cancelled", None)]
    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []  # the folder the failed move left is gone


async def test_h4_a_folder_with_content_that_was_not_ours_is_not_deleted_on_cancel(
    world: _World,
) -> None:
    stale = world.root / "queue" / "1"
    stale.mkdir(parents=True)
    (stale / "original.txt").write_bytes(b"someone else's bytes")
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None  # the new job cannot take a folder that already exists

    assert (stale / "original.txt").read_bytes() == b"someone else's bytes"
    assert [row[:3] for row in await _rows()] == [(1, "cancelled", None)]
    assert path.read_bytes() == _TEXT


async def test_h5_a_staging_name_ending_in_a_dot_or_space_is_logged_once_and_counted(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    if sys.platform != "win32":
        pytest.skip("only Windows hides a file behind a name that ends in a dot or a space")
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    queue = world.root / "queue"
    queue.mkdir(parents=True)
    extended = "\\\\?\\"  # the prefix that lets the test create the name Win32 would strip
    raws = [extended + str(queue / f"{_STAGING_PREFIX}{tail}") for tail in ("punto.txt.", "x.txt ")]
    for raw in raws:
        with Path(raw).open("wb") as handle:
            handle.write(_TEXT)
    try:
        for _ in range(3):
            assert await document_inbox.intake_once(_NOW) is None

        assert _intake_logs(caplog) == [("ignored", "leftover_stuck")] * 2  # once per entry
        assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0, 2)
    finally:
        for raw in raws:
            Path(raw).unlink(missing_ok=True)


# --- leftovers: entries only, never walked (R-2) --------------------------------------------


async def test_an_empty_staging_folder_is_deleted_and_logged(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    queue = world.root / "queue"
    (queue / f"{_STAGING_PREFIX}carpeta").mkdir(parents=True)

    assert await document_inbox.intake_once(_NOW) is None
    assert await document_inbox.intake_once(_NOW) is None

    assert _queue_entries(world) == []
    assert _intake_logs(caplog) == [("ignored", "leftover")]


async def test_a_non_empty_staging_folder_is_never_walked_and_is_logged_once(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    folder = world.root / "queue" / f"{_STAGING_PREFIX}carpeta"
    folder.mkdir(parents=True)
    (folder / "x.txt").write_bytes(_TEXT)
    _junction(folder / "enlace", victim)

    for _ in range(3):
        assert await document_inbox.intake_once(_NOW) is None

    assert _snapshot(victim) == before
    assert (folder / "x.txt").read_bytes() == _TEXT
    assert _intake_logs(caplog) == [("ignored", "leftover_stuck")]


# --- round 5: after the file left the inbox, any failure of ours gives it back --------------


async def test_n5_a_database_error_before_the_job_row_gives_the_file_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    locked = AsyncMock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(document_inbox_jobs, "insert_job", locked)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None  # no exception leaves the tick

    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []
    assert await _rows() == []
    records = [vars(r) for r in caplog.records if getattr(r, "event", None) == "document.intake"]
    assert [(r["outcome"], r["reason"], r["error"]) for r in records] == [
        ("ignored", "check_failed", "OperationalError")
    ]
    assert "locked" not in " ".join(record.getMessage() for record in caplog.records)


async def test_n5_a_read_error_while_hashing_gives_the_file_back_and_logs_the_errno(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")

    def unreadable(path: Path) -> str:
        raise PermissionError(errno.EACCES, f"denied {path}")

    monkeypatch.setattr(files, "sha256_of", unreadable)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []
    assert await _rows() == []
    records = [vars(r) for r in caplog.records if getattr(r, "event", None) == "document.intake"]
    assert [(r["outcome"], r["reason"], r["errno"]) for r in records] == [
        ("ignored", "check_failed", errno.EACCES)
    ]
    assert "denied" not in " ".join(record.getMessage() for record in caplog.records)


async def test_n5_a_gate_read_error_is_not_a_refusal_and_gives_the_file_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(path: Path, rule: document_gate.FormatRule) -> None:
        raise document_gate.DocumentRefusedError(document_gate.UNREADABLE) from OSError(
            errno.EIO, "disk error"
        )

    monkeypatch.setattr(document_inbox, "check_file", unreadable)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    assert await _stable() is None

    assert path.read_bytes() == _TEXT  # the file is fine: our read failed
    assert _queue_entries(world) == []
    assert await _rows() == []


async def test_n5_a_failure_to_place_the_file_cancels_the_job_and_gives_the_file_back(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")

    def broken(root: Path, staged: Path, job_id: int) -> None:
        raise OSError(errno.ENOSPC, "no space", str(staged))  # an OSError text carries its path

    monkeypatch.setattr(document_inbox, "_place", broken)
    caplog.set_level(logging.DEBUG)

    assert await _stable() is None

    [row] = await _rows()
    assert row[:4] == (1, "cancelled", None, None)  # no refusal text for a file that is fine
    assert path.read_bytes() == _TEXT
    assert _queue_entries(world) == []
    text = " ".join(record.getMessage() + str(record.exc_text) for record in caplog.records)
    # Not ``str(world.root)``: a traceback shows a Windows path with its backslashes doubled.
    assert _STAGING_PREFIX not in text
    assert world.root.parent.name not in text


async def test_g1_a_give_back_through_a_folder_swapped_for_a_junction_keeps_the_file_staged(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    monkeypatch.setattr(document_inbox, "_EXCLUSIVE_TRIES", 2)
    victim = _victim(world.root.parent)
    before = _snapshot(victim)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    normal = world.root / "inbox" / _NORMAL
    calls: list[Path] = []

    def busy(path: Path) -> files.Hold:
        calls.append(path)
        if len(calls) == 2:  # the last check: the folder is swapped just before the give-back
            normal.rename(normal.with_name("normal-real"))
            _junction(normal, victim)
        raise files.FileInUseError(errno.EACCES, "held")

    monkeypatch.setattr(files, "hold", busy)
    await document_inbox.intake_once(_NOW)
    assert await document_inbox.intake_once(_NOW) is None  # try 1: staged
    assert await document_inbox.intake_once(_NOW) is None  # try 2: swap, then the give-back

    assert _snapshot(victim) == before  # nothing went into the junction's target
    [kept] = _staged(world)
    assert kept.read_bytes() == _TEXT
    assert _intake_logs(caplog) == [("refused", "folder_not_plain")]
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0, 1)


async def test_g4_a_file_kept_staged_is_logged_once_per_process_and_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    monkeypatch.setattr(document_inbox, "_EXCLUSIVE_TRIES", 2)

    def busy(path: Path) -> files.Hold:
        raise files.FileInUseError(errno.EACCES, "held")

    monkeypatch.setattr(files, "hold", busy)
    path = _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    assert await document_inbox.intake_once(_NOW) is None  # staged, try 1
    path.mkdir()  # the owner's folder now has something at that name

    for _ in range(4):
        assert await document_inbox.intake_once(_NOW) is None

    [kept] = _staged(world)
    assert kept.read_bytes() == _TEXT
    assert _intake_logs(caplog) == [("ignored", "restore_blocked")]
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0, 1)


@_WINDOWS_ONLY
async def test_g3_cancelling_the_intake_while_the_file_is_held_releases_the_hold(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    real_check = document_inbox.check_file

    def blocking(path: Path, rule: document_gate.FormatRule) -> None:
        entered.set()
        release.wait(10)
        real_check(path, rule)

    monkeypatch.setattr(document_inbox, "check_file", blocking)
    _drop(world, _NORMAL, f"{_CANARY_STEM}.txt")
    await document_inbox.intake_once(_NOW)
    task = asyncio.ensure_future(document_inbox.intake_once(_NOW))
    assert await asyncio.to_thread(entered.wait, 10)

    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    [staged] = _staged(world)
    moved = staged.with_name("liberado.txt")
    for _ in range(100):  # the worker thread is still finishing when the task is cancelled
        try:
            staged.rename(moved)
        except PermissionError:
            await asyncio.sleep(0.02)
        else:
            break
    assert moved.read_bytes() == _TEXT  # the hold was closed: nothing keeps the file locked


# --- crash leftovers are given back, never deleted (ruling 3) -----------------------------


async def test_a_staged_file_left_by_a_crash_is_restored_to_the_sensitive_folder(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    queue = world.root / "queue"
    queue.mkdir(parents=True)
    leftover = queue / f"{_STAGING_PREFIX}deadbeef.pdf"
    leftover.write_bytes(_TEXT)

    assert await document_inbox.intake_once(_NOW) is None

    assert not leftover.exists()
    [recovered] = (world.root / "inbox" / _SENSITIVE).iterdir()
    assert recovered.name.startswith("recuperado-")
    assert recovered.suffix == ".pdf"  # the extension is kept: the format is known
    assert recovered.read_bytes() == _TEXT
    assert _intake_logs(caplog) == [("ignored", "leftover_restored")]


async def test_a_staged_file_that_cannot_be_restored_is_left_logged_once_and_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_inbox")
    queue = world.root / "queue"
    queue.mkdir(parents=True)
    leftover = queue / f"{_STAGING_PREFIX}atascado.txt"
    leftover.write_bytes(_TEXT)

    def blocked(staged: Path, original: Path) -> bool:
        return False

    monkeypatch.setattr(files, "restore", blocked)

    for _ in range(4):
        assert await document_inbox.intake_once(_NOW) is None

    assert leftover.read_bytes() == _TEXT  # never deleted
    assert _intake_logs(caplog) == [("ignored", "leftover_stuck")]
    assert await document_inbox.ignored_in_inbox() == document_inbox.IgnoredInInbox(0, 0, 1)


# --- settings ----------------------------------------------------------------------------


def test_the_settings_have_their_defaults_and_the_env_example_names_them() -> None:
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    text = env_example.read_text(encoding="utf-8")

    assert Settings.model_fields["documents_dir"].default == Path("data/documents")
    assert "\nDOCUMENTS_DIR=data/documents\n" in text
