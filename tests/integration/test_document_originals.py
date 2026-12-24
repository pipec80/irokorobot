"""The kept originals: the file store, the worker's store step and its crash repair (Plan 0093 Task 8).

Two halves. The first drives ``memory/document_originals.py`` on a temporary folder (the name, the
move out of the queue, the copy ``docs add`` makes, every refusal of a link, a junction or a second
name). The second drives the worker's store step on a real temporary database with the same world
the queue's own tests use: an approved job is stored at the next idle tick, its original is kept
under ``originals/<sha256><suffix>``, the staged text is erased at byte level, a crash at any step
is repaired, a replacement stores the new source before it deletes the old one through the
register. Every name and text is an invented canary.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from server.exceptions import BrainMemoryError
from server.memory import (
    admin_docs_queue,
    admin_docs_review,
    deletion_register,
    document_jobs,
    document_originals,
    document_queue,
    document_queue_store,
    document_store,
)
from server.memory.declarative import upsert_entity
from server.memory.document_gate import rule_for
from server.memory.document_jobs import JobApproval, JobState, Lane
from server.memory.document_originals import (
    ORIGINALS_DIR,
    Kept,
    OriginalChangedError,
    OriginalConflictError,
    copy_original,
    discard_copy,
    find_kept,
    keep_from_queue,
    original_name,
)
from server.memory.document_queue_files import Original
from server.memory.document_store import NewSection, NewSource
from server.settings import settings
from server.timestamps import instant_text

from server import db
from tests.integration import test_document_queue as queue_tests
from tests.integration.test_document_queue import (
    _DAY,
    _Fake,
    _file_bytes,
    _original,
    _queue_job,
    _queue_recording,
    _row,
    _state,
    _tick,
    _use,
    _World,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import ModuleType

pytestmark = pytest.mark.integration

#: The queue tests' world (a temporary database, an armed gate, a documents folder), shared here.
world = queue_tests.world

_DATA = b"epicrisis canaria, texto del archivo"
_SHA = hashlib.sha256(_DATA).hexdigest()


def _queued(root: Path, name: str = "original.txt", data: bytes = _DATA) -> Path:
    """A file as the intake leaves it, in ``queue/7/``."""
    folder = root / "queue" / "7"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _checked(path: Path) -> Original:
    """What ``check_original`` would have found: the file's rule and its signature."""
    info = path.lstat()
    return Original(path, rule_for(path), (info.st_size, info.st_mtime_ns, info.st_ino))


def _kept_path(root: Path, suffix: str = ".txt") -> Path:
    return root / ORIGINALS_DIR / f"{_SHA}{suffix}"


def _junction(link: Path, target: Path) -> None:
    """Make a Windows junction (no privilege needed); skip where that is not possible."""
    if sys.platform != "win32":
        pytest.skip("a junction is a Windows reparse point")
    result = subprocess.run(  # noqa: S603 - fixed arguments, canary paths of a temporary folder
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("this system does not let the test create a junction")


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("this machine may not make symbolic links")


# --- O1: the name is the hash and a closed suffix, never a file name -----------------------------


def test_the_name_is_the_hash_and_a_suffix_of_the_gates_own_table() -> None:
    assert original_name(_SHA, ".txt") == f"{_SHA}.txt"
    assert original_name(_SHA, ".pdf") == f"{_SHA}.pdf"
    assert original_name(_SHA, ".mp4") == f"{_SHA}.mp4"


@pytest.mark.parametrize(
    "sha",
    ["", "abc", "A" * 64, "g" * 64, "a" * 63, "a" * 65, "../" + "a" * 61, "a" * 60 + "..\\x"],
)
def test_a_hash_that_is_not_64_lower_case_hex_digits_names_nothing(sha: str) -> None:
    with pytest.raises(ValueError, match="hash"):
        original_name(sha, ".txt")


@pytest.mark.parametrize(
    "suffix", ["", ".", ".exe", ".PDF", ".Txt", "txt", "../x.txt", ".txt/..", ".txt ", ".t\\xt"]
)
def test_a_suffix_outside_the_gates_table_names_nothing(suffix: str) -> None:
    with pytest.raises(ValueError, match="suffix"):
        original_name(_SHA, suffix)


# --- O4: moving out of the queue ------------------------------------------------------------------


def test_a_checked_file_is_moved_to_originals_under_its_hash(tmp_path: Path) -> None:
    queued = _queued(tmp_path)

    kept = keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert kept is Kept.MOVED
    assert not queued.exists()
    assert _kept_path(tmp_path).read_bytes() == _DATA
    assert sorted(entry.name for entry in (tmp_path / ORIGINALS_DIR).iterdir()) == [f"{_SHA}.txt"]


def test_the_suffix_comes_from_the_queued_file_through_the_closed_table(tmp_path: Path) -> None:
    queued = _queued(tmp_path, "original.pdf", b"%PDF-1.4 canario")
    sha = hashlib.sha256(b"%PDF-1.4 canario").hexdigest()

    keep_from_queue(tmp_path, _checked(queued), sha)

    assert (tmp_path / ORIGINALS_DIR / f"{sha}.pdf").read_bytes() == b"%PDF-1.4 canario"


def test_a_kept_file_with_the_same_bytes_is_kept_and_ours_is_deleted(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    (tmp_path / ORIGINALS_DIR).mkdir()
    _kept_path(tmp_path).write_bytes(_DATA)

    kept = keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert kept is Kept.ALREADY
    assert not queued.exists()
    assert _kept_path(tmp_path).read_bytes() == _DATA


def test_a_kept_file_with_other_bytes_under_the_name_is_never_replaced(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    (tmp_path / ORIGINALS_DIR).mkdir()
    _kept_path(tmp_path).write_bytes(b"otro contenido canario")

    with pytest.raises(OriginalConflictError):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert _kept_path(tmp_path).read_bytes() == b"otro contenido canario"
    assert queued.read_bytes() == _DATA


def test_a_link_under_the_final_name_is_not_trusted_even_with_the_same_bytes(
    tmp_path: Path,
) -> None:
    queued = _queued(tmp_path)
    elsewhere = tmp_path / "ajeno.txt"
    elsewhere.write_bytes(_DATA)
    (tmp_path / ORIGINALS_DIR).mkdir()
    _symlink(_kept_path(tmp_path), elsewhere)

    with pytest.raises(OriginalConflictError):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert queued.read_bytes() == _DATA
    assert elsewhere.read_bytes() == _DATA


def test_originals_that_is_a_symbolic_link_is_never_written_through(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    victim = tmp_path / "ajena"
    victim.mkdir()
    _symlink(tmp_path / ORIGINALS_DIR, victim, directory=True)

    with pytest.raises(OSError, match="real folder"):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert list(victim.iterdir()) == []
    assert queued.read_bytes() == _DATA


def test_originals_that_is_a_junction_is_never_written_through(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    victim = tmp_path / "ajena"
    victim.mkdir()
    _junction(tmp_path / ORIGINALS_DIR, victim)

    with pytest.raises(OSError, match="real folder"):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert list(victim.iterdir()) == []
    assert queued.read_bytes() == _DATA


def test_originals_that_is_a_file_is_refused(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    (tmp_path / ORIGINALS_DIR).write_bytes(b"no soy una carpeta")

    with pytest.raises(OSError, match="real folder"):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert queued.read_bytes() == _DATA


def test_a_file_that_changed_since_it_was_checked_is_not_kept(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    checked = _checked(queued)
    queued.write_bytes(_DATA + b" cambiado despues del repaso")

    with pytest.raises(OriginalChangedError):
        keep_from_queue(tmp_path, checked, _SHA)

    assert not _kept_path(tmp_path).exists()
    assert queued.exists()


def test_a_file_with_a_second_name_is_not_kept(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    checked = _checked(queued)
    try:
        (tmp_path / "otro-nombre.txt").hardlink_to(queued)
    except OSError:
        pytest.skip("this machine may not make hard links")

    with pytest.raises(OriginalChangedError):
        keep_from_queue(tmp_path, checked, _SHA)

    assert not _kept_path(tmp_path).exists()


def test_the_first_keep_creates_the_folder_and_a_second_one_reuses_it(tmp_path: Path) -> None:
    first = _queued(tmp_path)
    keep_from_queue(tmp_path, _checked(first), _SHA)
    other = b"otro canario"
    second = _queued(tmp_path, "original.md", other)

    keep_from_queue(tmp_path, _checked(second), hashlib.sha256(other).hexdigest())

    assert len(list((tmp_path / ORIGINALS_DIR).iterdir())) == 2


# --- finding a kept original (the repair of a crash) ----------------------------------------------


def test_a_kept_original_is_found_by_its_hash_whatever_its_suffix(tmp_path: Path) -> None:
    (tmp_path / ORIGINALS_DIR).mkdir()
    _kept_path(tmp_path, ".pdf").write_bytes(_DATA)

    assert find_kept(tmp_path, _SHA) == _kept_path(tmp_path, ".pdf")


def test_nothing_is_found_where_nothing_was_kept_and_nothing_is_created(tmp_path: Path) -> None:
    assert find_kept(tmp_path, _SHA) is None
    assert not (tmp_path / ORIGINALS_DIR).exists()
    (tmp_path / ORIGINALS_DIR).mkdir()
    (tmp_path / ORIGINALS_DIR / f"{_SHA}.exe").write_bytes(_DATA)
    (tmp_path / ORIGINALS_DIR / f"{'b' * 64}.txt").write_bytes(_DATA)
    assert find_kept(tmp_path, _SHA) is None


def test_a_linked_entry_is_not_a_kept_original(tmp_path: Path) -> None:
    (tmp_path / ORIGINALS_DIR).mkdir()
    elsewhere = tmp_path / "ajeno.txt"
    elsewhere.write_bytes(_DATA)
    _symlink(_kept_path(tmp_path), elsewhere)

    assert find_kept(tmp_path, _SHA) is None


# --- O9: docs add copies, never moves ---------------------------------------------------------------


def test_a_copy_keeps_the_owners_file_where_it_is(tmp_path: Path) -> None:
    source = tmp_path / "mi-carpeta" / "informe-canario.txt"
    source.parent.mkdir()
    source.write_bytes(_DATA)

    result = copy_original(tmp_path / "documents", source, _SHA)

    assert result.created is True
    assert result.path == tmp_path / "documents" / ORIGINALS_DIR / f"{_SHA}.txt"
    assert result.path.read_bytes() == _DATA
    assert source.read_bytes() == _DATA
    assert [e.name for e in result.path.parent.iterdir()] == [f"{_SHA}.txt"]  # no temp file


def test_a_copy_of_a_file_already_kept_with_the_same_bytes_writes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "documents"
    (root / ORIGINALS_DIR).mkdir(parents=True)
    _kept_path(root).write_bytes(_DATA)
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)

    result = copy_original(root, source, _SHA)

    assert result.created is False
    assert [e.name for e in (root / ORIGINALS_DIR).iterdir()] == [f"{_SHA}.txt"]


def test_a_copy_onto_other_bytes_under_the_name_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "documents"
    (root / ORIGINALS_DIR).mkdir(parents=True)
    _kept_path(root).write_bytes(b"otro contenido canario")
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)

    with pytest.raises(OriginalConflictError):
        copy_original(root, source, _SHA)

    assert _kept_path(root).read_bytes() == b"otro contenido canario"


def test_a_file_that_changed_between_the_hash_and_the_copy_is_not_kept(tmp_path: Path) -> None:
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA + b" cambiado")

    with pytest.raises(OriginalChangedError):
        copy_original(tmp_path / "documents", source, _SHA)

    assert list((tmp_path / "documents" / ORIGINALS_DIR).iterdir()) == []
    assert source.read_bytes() == _DATA + b" cambiado"


def test_a_copy_that_fails_midway_leaves_no_half_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)

    def full(_descriptor: int) -> None:
        raise OSError(errno.ENOSPC, "disco lleno")

    monkeypatch.setattr(document_originals.os, "fsync", full)

    with pytest.raises(OSError, match="disco lleno"):
        copy_original(tmp_path / "documents", source, _SHA)

    assert list((tmp_path / "documents" / ORIGINALS_DIR).iterdir()) == []
    assert source.read_bytes() == _DATA


def test_a_stale_temporary_file_of_an_earlier_run_does_not_stop_a_copy(tmp_path: Path) -> None:
    root = tmp_path / "documents"
    (root / ORIGINALS_DIR).mkdir(parents=True)
    (root / ORIGINALS_DIR / f".{_SHA}.tmp").write_bytes(b"restos de un corte de luz")
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)

    result = copy_original(root, source, _SHA)

    assert result.path.read_bytes() == _DATA
    assert [e.name for e in (root / ORIGINALS_DIR).iterdir()] == [f"{_SHA}.txt"]


def test_discarding_a_copy_deletes_only_what_the_add_created(tmp_path: Path) -> None:
    root = tmp_path / "documents"
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)
    created = copy_original(root, source, _SHA)
    discard_copy(root, created)
    assert not created.path.exists()

    (root / ORIGINALS_DIR).mkdir(exist_ok=True)
    _kept_path(root).write_bytes(_DATA)
    existing = copy_original(root, source, _SHA)
    discard_copy(root, existing)
    assert existing.path.read_bytes() == _DATA


# --- fix round: one file per hash, never a clobber, a kept file that is the hashed one -----------


def _hidden_from_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``_same_bytes_kept`` blind, as if the name appeared between the check and the move."""
    monkeypatch.setattr(document_originals, "_same_bytes_kept", lambda _target, _sha256: False)


def test_a_jpg_and_a_jpeg_of_the_same_bytes_keep_one_file(tmp_path: Path) -> None:
    data = b"\xff\xd8\xff imagen canaria"
    sha = hashlib.sha256(data).hexdigest()
    queued = _queued(tmp_path, "original.jpg", data)
    root = tmp_path / "documents"
    keep_from_queue(root, _checked(queued), sha)
    owners_file = tmp_path / "foto.jpeg"
    owners_file.write_bytes(data)

    copied = copy_original(root, owners_file, sha)

    assert copied.created is False
    assert copied.path == root / ORIGINALS_DIR / f"{sha}.jpg"
    assert sorted(e.name for e in (root / ORIGINALS_DIR).iterdir()) == [f"{sha}.jpg"]


def test_a_queued_jpeg_is_not_kept_twice_when_a_jpg_of_the_same_bytes_is_kept(
    tmp_path: Path,
) -> None:
    data = b"\xff\xd8\xff imagen canaria"
    sha = hashlib.sha256(data).hexdigest()
    root = tmp_path / "documents"
    owners_file = tmp_path / "foto.jpg"
    owners_file.write_bytes(data)
    copy_original(root, owners_file, sha)
    queued = _queued(tmp_path, "original.jpeg", data)

    kept = keep_from_queue(root, _checked(queued), sha)

    assert kept is Kept.ALREADY
    assert not queued.exists()
    assert sorted(e.name for e in (root / ORIGINALS_DIR).iterdir()) == [f"{sha}.jpg"]


def test_other_bytes_under_another_suffix_of_the_hash_are_never_taken_for_ours(
    tmp_path: Path,
) -> None:
    queued = _queued(tmp_path, "original.jpg", _DATA)
    (tmp_path / ORIGINALS_DIR).mkdir()
    (tmp_path / ORIGINALS_DIR / f"{_SHA}.jpeg").write_bytes(b"otro contenido canario")

    with pytest.raises(OriginalConflictError):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert queued.read_bytes() == _DATA


def test_a_name_that_appears_before_the_move_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename replaces silently on POSIX: the move must refuse on every system alike."""
    queued = _queued(tmp_path)
    (tmp_path / ORIGINALS_DIR).mkdir()
    _kept_path(tmp_path).write_bytes(b"otro contenido canario")
    _hidden_from_the_check(monkeypatch)

    with pytest.raises(OriginalConflictError):
        keep_from_queue(tmp_path, _checked(queued), _SHA)

    assert _kept_path(tmp_path).read_bytes() == b"otro contenido canario"
    assert queued.read_bytes() == _DATA


def test_a_name_that_appears_before_the_copy_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "documents"
    (root / ORIGINALS_DIR).mkdir(parents=True)
    _kept_path(root).write_bytes(b"otro contenido canario")
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)
    _hidden_from_the_check(monkeypatch)

    with pytest.raises(OriginalConflictError):
        copy_original(root, source, _SHA)

    assert _kept_path(root).read_bytes() == b"otro contenido canario"
    assert [e.name for e in (root / ORIGINALS_DIR).iterdir()] == [f"{_SHA}.txt"]  # no temporary


def test_a_file_rewritten_in_place_after_the_check_is_not_kept_under_the_hash(
    tmp_path: Path,
) -> None:
    """Same size, same time, same index: only a hash of what was moved tells."""
    data = b"epicrisis canaria AAAA"
    sha = hashlib.sha256(data).hexdigest()
    queued = _queued(tmp_path, data=data)
    checked = _checked(queued)
    before = queued.stat()
    queued.write_bytes(b"epicrisis canaria BBBB")
    os.utime(queued, ns=(before.st_atime_ns, before.st_mtime_ns))

    with pytest.raises(OriginalConflictError):
        keep_from_queue(tmp_path, checked, sha)

    assert not (tmp_path / ORIGINALS_DIR / f"{sha}.txt").exists()
    assert list((tmp_path / ORIGINALS_DIR).iterdir()) == []


def test_a_copy_whose_bytes_are_not_the_hash_leaves_nothing_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "documents"
    source = tmp_path / "informe.txt"
    source.write_bytes(_DATA)

    def wrong(_source: Path, temporary: Path, _sha256: str) -> None:
        temporary.write_bytes(b"otro contenido canario")  # what a bad disk or a race leaves

    monkeypatch.setattr(document_originals, "_write_temporary", wrong)

    with pytest.raises(OriginalConflictError):
        copy_original(root, source, _SHA)

    assert list((root / ORIGINALS_DIR).iterdir()) == []


def test_the_sweep_deletes_the_half_copies_a_crash_left_and_nothing_else(tmp_path: Path) -> None:
    folder = tmp_path / ORIGINALS_DIR
    folder.mkdir()
    (folder / f".{_SHA}.tmp").write_bytes(_DATA[:5])
    (folder / f".{'b' * 64}.tmp").write_bytes(_DATA[:3])
    _kept_path(tmp_path).write_bytes(_DATA)
    (folder / "notas.tmp").write_bytes(b"x")

    swept = document_originals.sweep_temporaries(tmp_path)

    assert swept == 2
    assert sorted(e.name for e in folder.iterdir()) == [f"{_SHA}.txt", "notas.tmp"]


def test_the_sweep_removes_a_link_as_an_entry_and_never_touches_its_target(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "documents" / ORIGINALS_DIR
    folder.mkdir(parents=True)
    victim = tmp_path / "victima.txt"
    victim.write_bytes(b"VICTIMA")
    _symlink(folder / f".{_SHA}.tmp", victim)

    assert document_originals.sweep_temporaries(tmp_path / "documents") == 1

    assert victim.read_bytes() == b"VICTIMA"
    assert list(folder.iterdir()) == []


def test_the_sweep_creates_nothing_where_nothing_was_kept(tmp_path: Path) -> None:
    assert document_originals.sweep_temporaries(tmp_path / "documents") == 0
    assert not (tmp_path / "documents").exists()


def _crashed_move(root: Path, data: bytes = _DATA) -> tuple[Path, Path]:
    """What a power cut between the link and the removal leaves: one file under two names."""
    queued = _queued(root, data=data)
    (root / ORIGINALS_DIR).mkdir(exist_ok=True)
    kept = _kept_path(root)
    os.link(queued, kept)
    return queued, kept


def test_an_interrupted_move_is_completed_by_dropping_the_queue_name(tmp_path: Path) -> None:
    queued, kept = _crashed_move(tmp_path)

    done = document_originals.complete_interrupted_move(tmp_path, queued.parent, _SHA)

    assert done is True
    assert not queued.exists()
    assert kept.read_bytes() == _DATA
    assert kept.stat().st_nlink == 1
    assert find_kept(tmp_path, _SHA) == kept


def test_an_interrupted_move_whose_kept_bytes_are_not_the_hash_is_left_alone(
    tmp_path: Path,
) -> None:
    queued, kept = _crashed_move(tmp_path, b"otro contenido canario")

    assert document_originals.complete_interrupted_move(tmp_path, queued.parent, _SHA) is False

    assert queued.exists()
    assert kept.exists()


def test_two_unrelated_files_are_not_an_interrupted_move(tmp_path: Path) -> None:
    queued = _queued(tmp_path)
    (tmp_path / ORIGINALS_DIR).mkdir()
    _kept_path(tmp_path).write_bytes(_DATA)  # the same bytes, another file: not one file twice

    assert document_originals.complete_interrupted_move(tmp_path, queued.parent, _SHA) is False

    assert queued.exists()


def test_nothing_is_completed_where_there_is_no_queue_folder_or_no_original(
    tmp_path: Path,
) -> None:
    assert (
        document_originals.complete_interrupted_move(tmp_path, tmp_path / "queue" / "7", _SHA)
        is False
    )
    (tmp_path / ORIGINALS_DIR).mkdir()
    assert (
        document_originals.complete_interrupted_move(tmp_path, tmp_path / ORIGINALS_DIR, _SHA)
        is False
    )


# --- O2: the server never opens an original to parse it -------------------------------------------

_PARSERS = (
    "pypdf",
    "pypdfium2",
    "openpyxl",
    "docx",
    "PIL",
    "cv2",
    "rapidocr_onnxruntime",
    "rapidocr",
    "av",
    "faster_whisper",
)


def test_importing_the_store_path_loads_no_parser() -> None:
    """The worker's modules and the originals module import no parser (ADR 0042)."""
    program = (
        "import sys\n"
        "import server.memory.document_originals\n"
        "import server.memory.document_queue\n"
        "import server.memory.document_queue_store\n"
        f"print([m for m in {_PARSERS!r} if m in sys.modules])\n"
    )
    result = subprocess.run(  # noqa: S603 - the running interpreter and a fixed program
        [sys.executable, "-I", "-c", program],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == "[]"


def test_the_originals_module_names_no_parser_and_opens_no_original_for_reading() -> None:
    import ast  # noqa: PLC0415 - only this test reads source

    tree = ast.parse(Path(document_originals.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}

    assert not {name.split(".")[0] for name in imported} & set(_PARSERS)
    assert "server.memory.document_extract" not in imported


@pytest.mark.parametrize("module", [document_queue, document_queue_store])
def test_the_worker_and_its_store_name_no_parser_and_build_no_http_client(
    module: ModuleType,
) -> None:
    import ast  # noqa: PLC0415 - only this test reads source

    source = Path(str(module.__file__)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}

    assert not {name.split(".")[0] for name in imported} & set(_PARSERS)
    assert "AsyncClient(" not in source  # the lifespan's shared client is the only one (injected)


def test_the_store_and_the_review_share_one_level_rule_and_one_source_gone_text() -> None:
    assert admin_docs_review.stricter is document_store.stricter
    assert admin_docs_queue.SOURCE_GONE is document_jobs.SOURCE_GONE
    assert not hasattr(admin_docs_queue, "_SOURCE_GONE")
    assert not hasattr(document_queue, "_stricter")
    assert not hasattr(document_queue_store, "_stricter")


# === the worker's store step =======================================================================

_TITLE = "Informe canario"
_PAGE = "zzreceta tibia del canario.\n\nzzhorno tibio del canario."
_CODE = "DE89370400440532013000"
_PAGE_WITH_CODE = (
    f"zzreceta tibia del canario.\n\nCuenta {_CODE} canaria.\n\nzzhorno tibio del canario."
)
_THE_DAY = date(2026, 3, 3)
_EVENT = "document.job"


class _PowerCutError(BaseException):
    """The process dies here: not an ``Exception``, so nothing in the worker handles it."""


@pytest.fixture
async def owner(world: _World, monkeypatch: pytest.MonkeyPatch) -> int:
    """A ready owner for the worker, and an Ollama that does not answer (the cap alone applies)."""
    person = await upsert_entity(name="Canario", type="person")
    ready = AsyncMock(return_value=person)
    monkeypatch.setattr(document_queue_store, "get_ready_owner", ready)
    monkeypatch.setattr(document_queue, "get_ready_owner", ready)
    return person


async def _fetch(sql: str, *params: object) -> list[tuple[object, ...]]:
    cursor = await db.get_conn().execute(sql, params)
    rows = await cursor.fetchall()
    await cursor.close()
    return [tuple(row) for row in rows]


async def _sources() -> list[tuple[object, ...]]:
    return await _fetch(
        "SELECT id, owner_entity_id, title, level, format, file_sha256, document_date, "
        "pipeline_version, channel, sections FROM document_sources ORDER BY id"
    )


async def _bodies(source_id: int) -> list[str]:
    rows = await _fetch(
        "SELECT body FROM document_sections WHERE source_id = ? ORDER BY position", source_id
    )
    return [str(row[0]) for row in rows]


async def _audit() -> list[tuple[object, ...]]:
    return await _fetch(
        "SELECT operation, target_kind, field_id, outcome, reason FROM admin_audit ORDER BY id"
    )


async def _unit_count(job_id: int) -> int:
    rows = await _fetch("SELECT count(*) FROM document_job_units WHERE job_id = ?", job_id)
    return int(str(rows[0][0]))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _kept(world: _World, data: bytes, suffix: str = ".txt") -> Path:
    return world.root / ORIGINALS_DIR / f"{_sha(data)}{suffix}"


def _queue_folder(world: _World, job_id: int) -> Path:
    return world.root / "queue" / str(job_id)


async def _approve(
    job_id: int,
    *,
    title: str = _TITLE,
    level: document_store.DocumentLevel = "normal",
    day: date | None = None,
    replaces: int | None = None,
) -> None:
    approval = JobApproval(title=title, level=level, document_date=day, replaces_source_id=replaces)
    async with db.transaction() as conn:
        await document_jobs.approve(conn, job_id, approval)


async def _approved(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    page: str = _PAGE,
    *,
    title: str = _TITLE,
    level: document_store.DocumentLevel = "normal",
    day: date | None = None,
    replaces: int | None = None,
) -> int:
    """A job read by the worker (one page) and approved by the owner, waiting for its store."""
    _use(monkeypatch, _Fake([page]))
    job_id = await _queue_job(world)
    await _tick(world, _DAY)
    assert await _state(job_id) == "read"
    await _approve(job_id, title=title, level=level, day=day, replaces=replaces)
    return job_id


async def _old_source(
    owner: int,
    *,
    sha: str,
    title: str = "Informe viejo",
    level: document_store.DocumentLevel = "sensitive",
) -> int:
    source = NewSource(
        owner_entity_id=owner,
        title=title,
        file_sha256=sha,
        format="txt",
        level=level,
        channel="admin_local",
        loaded_at=instant_text(_DAY),
        loaded_by_entity_id=None,
        pipeline_version="legacy",
    )
    async with db.transaction() as conn:
        return await document_store.insert_source(
            conn, source=source, sections=[NewSection(0, "", "texto viejo canario")]
        )


async def _restart(monkeypatch: pytest.MonkeyPatch) -> int:
    """What a new process does first: forget the memory of the old one, replay, repair."""
    monkeypatch.setattr(document_queue, "_state", document_queue._State())
    await deletion_register.replay_register()
    return await document_queue_store.repair_stored(document_queue._HOST)


async def test_an_approved_job_is_stored_at_the_next_idle_tick_and_its_original_is_kept(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch, day=_THE_DAY)
    data = _original(world, job_id).read_bytes()
    assert await _sources() == []

    await _tick(world, _DAY)

    ((source_id, *fields),) = await _sources()
    assert fields == [
        owner,
        _TITLE,
        "normal",
        "txt",
        _sha(data),
        "2026-03-03",
        document_store.current_pipeline_version(),
        "admin_local",
        2,
    ]
    assert await _bodies(int(str(source_id))) == [
        "zzreceta tibia del canario.",
        "zzhorno tibio del canario.",
    ]
    assert _kept(world, data).read_bytes() == data
    assert not _queue_folder(world, job_id).exists()
    assert (await _row(job_id))[0] == "stored"
    assert await _unit_count(job_id) == 0
    assert await _audit() == [("add", "document", str(source_id), "applied", f"job:{job_id}")]


async def test_a_busy_gate_keeps_an_approved_job_waiting(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    world.gate.request_started()

    await _tick(world, _DAY)

    assert await _sources() == []
    assert await _state(job_id) == "approved"
    assert _original(world, job_id).exists()


async def test_a_turn_during_the_originals_check_leaves_the_job_approved(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-hash of a big file takes a while; a turn that starts meanwhile wins."""
    job_id = await _approved(world, monkeypatch)
    real = document_queue.files.sha256_of
    loop = asyncio.get_running_loop()

    def hashing(path: Path) -> str:
        loop.call_soon_threadsafe(world.gate.request_started)
        return real(path)

    monkeypatch.setattr(document_queue.files, "sha256_of", hashing)

    await _tick(world, _DAY)

    assert await _sources() == []
    assert await _state(job_id) == "approved"
    assert _original(world, job_id).exists()


async def test_a_turn_during_the_fitting_stops_the_embeddings_and_the_next_tick_stores_the_job(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fitting asks the gate between its embeddings; nothing is claimed or written meanwhile."""
    job_id = await _approved(world, monkeypatch)
    embeds: list[str] = []

    def a_turn_begins_at_the_first_embed(request: httpx.Request) -> httpx.Response:
        embeds.append(str(json.loads(request.content)["input"]))
        if len(embeds) == 1:
            world.gate.request_started()
        return httpx.Response(200, json={"embeddings": [[0.0]], "prompt_eval_count": 10})

    transport = httpx.MockTransport(a_turn_begins_at_the_first_embed)
    async with httpx.AsyncClient(transport=transport) as client:
        await document_queue.run_tick(_DAY, world.transcribe, client)

        assert len(embeds) == 1  # the second section was never asked about
        assert await _sources() == []
        assert await _state(job_id) == "approved"
        assert document_queue._state.retries[job_id] == 0  # no strike: it is not a failure
        assert job_id not in document_queue._state.parked_until

        world.gate.request_finished()
        await document_queue.run_tick(_DAY + timedelta(hours=1), world.transcribe, client)

    assert len(await _sources()) == 1
    assert await _state(job_id) == "stored"


async def test_the_minutes_of_a_recording_are_stored_as_one_page(world: _World, owner: int) -> None:
    job_id = await _queue_recording(world, 70)
    claimed = await document_jobs.claim_next(frozenset(Lane))
    assert claimed is not None
    assert claimed.id == job_id
    await document_jobs.stage_unit(job_id, 0, "primer minuto canario", None)
    await document_jobs.stage_unit(job_id, 1, "", None)
    await document_jobs.stage_unit(job_id, 2, "tercer minuto canario", None)
    await document_jobs.advance(job_id, JobState.READ)
    await _approve(job_id)
    data = _original(world, job_id, ".wav").read_bytes()

    await _tick(world, _DAY)

    ((source_id, *_rest),) = await _sources()
    bodies = await _bodies(int(str(source_id)))
    assert len(bodies) == 1
    assert "primer minuto canario" in bodies[0]
    assert "tercer minuto canario" in bodies[0]
    assert _kept(world, data, ".wav").read_bytes() == data
    pages = await _fetch("SELECT page_from FROM document_sections WHERE source_id = ?", source_id)
    assert pages == [(None,)]


async def test_the_store_fits_its_sections_through_the_client_the_lifespan_lends(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _approved(world, monkeypatch)
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as lent:
        await document_queue.run_tick(_DAY, world.transcribe, lent)

    assert asked  # the sections were counted through that client and no other
    assert len(await _sources()) == 1


async def test_approved_jobs_wait_while_no_worker_runs_and_the_first_start_repairs_a_crash(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue is off by default: nothing stores, repairs or erases until it runs again."""
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()

    def power_cut(*_args: object) -> Kept:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store.originals, "keep_from_queue", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert len(await _sources()) == 1  # stored, the move not done

    # The queue is switched off: no worker starts, nothing ticks, nothing moves.
    assert await _state(job_id) == "approved"
    assert _original(world, job_id).exists()
    assert not (world.root / ORIGINALS_DIR).exists()

    async def stop(_seconds: float) -> None:
        raise asyncio.CancelledError  # the first tick of the restarted worker is its last

    with pytest.raises(asyncio.CancelledError):  # switched on again: repair first, then the tick
        await document_queue._loop(
            transcribe=world.transcribe,
            http_client=world.http_client,
            clock=lambda: _DAY,
            sleep=stop,
        )

    assert (await _row(job_id))[0] == "stored"
    assert _kept(world, data).read_bytes() == data
    assert len(await _sources()) == 1


# --- O6: the staged text vanishes at byte level --------------------------------------------------


async def test_a_dropped_section_leaves_no_byte_in_the_file_or_the_log_after_the_store(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch, _PAGE_WITH_CODE)
    assert _CODE.encode() in _file_bytes(settings.brain_db_path)  # the test means something

    await _tick(world, _DAY)

    ((source_id, *_rest),) = await _sources()
    assert await _bodies(int(str(source_id))) == [
        "zzreceta tibia del canario.",
        "zzhorno tibio del canario.",
    ]
    assert (await _row(job_id))[0] == "stored"
    assert _CODE.encode() not in _file_bytes(settings.brain_db_path)
    assert b"zzreceta tibia" in _file_bytes(settings.brain_db_path)  # the stored text is there
    assert await _audit() == [
        ("add", "document", str(source_id), "applied", f"job:{job_id};dropped_sections:1")
    ]


async def test_a_job_whose_original_changed_after_the_review_stores_nothing_and_erases_the_text(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch, _PAGE_WITH_CODE)
    _original(world, job_id).write_bytes(b"otro contenido canario despues del repaso")

    await _tick(world, _DAY)

    assert await _sources() == []
    assert await _audit() == []
    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_jobs.ORIGINAL_CHANGED)
    assert not _queue_folder(world, job_id).exists()
    assert not (world.root / ORIGINALS_DIR).exists()
    assert _CODE.encode() not in _file_bytes(settings.brain_db_path)


async def test_a_job_whose_original_is_gone_stores_nothing_and_is_refused(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    _original(world, job_id).unlink()

    await _tick(world, _DAY)

    assert await _sources() == []
    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_jobs.ORIGINAL_MISSING)


async def test_an_original_with_a_second_name_is_refused_at_the_store(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    try:
        (world.root / "otro-nombre.txt").hardlink_to(_original(world, job_id))
    except OSError:
        pytest.skip("this machine may not make hard links")

    await _tick(world, _DAY)

    assert await _sources() == []
    assert (await _row(job_id))[0] == "refused"


async def test_a_job_the_owner_cancelled_before_the_store_is_not_stored(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store re-checks ``approved`` inside its own transaction (compare and set)."""
    job_id = await _approved(world, monkeypatch)
    real = document_queue_store.staged_units

    async def cancelled_meanwhile(which: int) -> list[document_jobs.StagedUnit]:
        units = await real(which)
        await document_jobs.finish(which, JobState.CANCELLED)  # the owner's cancel lands here
        return units

    monkeypatch.setattr(document_queue_store, "staged_units", cancelled_meanwhile)

    await _tick(world, _DAY)

    assert await _sources() == []
    assert await _audit() == []
    assert (await _row(job_id))[0] == "cancelled"
    assert not (world.root / ORIGINALS_DIR).exists()


# --- O1, O4: the kept file's name and where it is written ------------------------------------------


async def test_the_kept_name_is_the_hash_and_the_queue_files_suffix_and_nothing_else(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([_PAGE]))
    job_id = await _queue_job(world, suffix=".pdf", stored="pdf", data=b"%PDF-1.4 canario uno")
    await _tick(world, _DAY)
    await _approve(job_id)
    data = b"%PDF-1.4 canario uno"

    await _tick(world, _DAY)

    names = [entry.name for entry in (world.root / ORIGINALS_DIR).iterdir()]
    assert names == [f"{_sha(data)}.pdf"]
    assert "informe-canario" not in " ".join(names)


async def test_a_junction_in_place_of_originals_is_never_written_through_and_the_job_waits(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    victim = world.root.parent / "ajena"
    victim.mkdir()
    link = world.root / ORIGINALS_DIR
    if sys.platform == "win32":
        result = subprocess.run(  # noqa: S603 - fixed arguments, canary paths of a temporary folder
            ["cmd", "/c", "mklink", "/J", str(link), str(victim)],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip("this system does not let the test create a junction")
    else:
        link.symlink_to(victim, target_is_directory=True)

    await _tick(world, _DAY)

    assert list(victim.iterdir()) == []
    assert await _state(job_id) == "approved"  # our failure: never a refusal
    assert _original(world, job_id).exists()


async def test_other_bytes_already_kept_under_the_name_are_never_replaced(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()
    (world.root / ORIGINALS_DIR).mkdir()
    _kept(world, data).write_bytes(b"otro contenido canario")

    await _tick(world, _DAY)

    assert _kept(world, data).read_bytes() == b"otro contenido canario"
    assert _original(world, job_id).read_bytes() == data
    assert await _state(job_id) == "approved"


async def test_the_same_bytes_already_kept_are_kept_and_the_queue_copy_goes(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()
    (world.root / ORIGINALS_DIR).mkdir()
    _kept(world, data).write_bytes(data)

    await _tick(world, _DAY)

    assert (await _row(job_id))[0] == "stored"
    assert _kept(world, data).read_bytes() == data
    assert not _queue_folder(world, job_id).exists()


# --- O5: every crash point is repaired at start-up --------------------------------------------------


async def test_a_crash_between_the_store_and_the_move_is_repaired_at_start_up(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()
    with monkeypatch.context() as cut:

        def power_cut(*_args: object) -> Kept:
            raise _PowerCutError

        cut.setattr(document_queue_store.originals, "keep_from_queue", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert len(await _sources()) == 1  # stored
    assert await _state(job_id) == "approved"
    assert _original(world, job_id).exists()  # the file is still where it was
    assert not (world.root / ORIGINALS_DIR).exists()

    assert await _restart(monkeypatch) == 1

    assert (await _row(job_id))[0] == "stored"
    assert _kept(world, data).read_bytes() == data
    assert not _queue_folder(world, job_id).exists()
    assert len(await _sources()) == 1
    assert len(await _audit()) == 1


async def test_a_crash_between_the_move_and_the_end_of_the_job_is_repaired(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()
    real = document_queue_store.finish

    async def power_cut(which: int, state: JobState, *, checkpoint: bool = True) -> None:
        if state is JobState.STORED:
            raise _PowerCutError
        await real(which, state, checkpoint=checkpoint)

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "finish", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert await _state(job_id) == "approved"
    assert _kept(world, data).read_bytes() == data

    assert await _restart(monkeypatch) == 1

    assert (await _row(job_id))[0] == "stored"
    assert len(await _sources()) == 1
    assert [entry.name for entry in (world.root / ORIGINALS_DIR).iterdir()] == [f"{_sha(data)}.txt"]


async def test_a_crash_before_the_store_leaves_the_job_for_the_next_tick(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "insert_source", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert await _sources() == []

    assert await _restart(monkeypatch) == 0  # nothing was stored: nothing to repair
    assert await _state(job_id) == "approved"
    await _tick(world, _DAY)

    assert (await _row(job_id))[0] == "stored"
    assert len(await _sources()) == 1


async def test_the_store_twice_never_duplicates_a_source_or_an_audit_row(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    await _tick(world, _DAY)
    assert await _restart(monkeypatch) == 0
    await _tick(world, _DAY, 2)

    assert (await _row(job_id))[0] == "stored"
    assert len(await _sources()) == 1
    assert len(await _audit()) == 1


async def test_the_loop_repairs_before_its_first_tick(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def repair(_host: object) -> int:
        order.append("repair")
        return 0

    async def tick(*_args: object) -> None:
        order.append("tick")
        raise asyncio.CancelledError

    monkeypatch.setattr(document_queue_store, "repair_stored", repair)
    monkeypatch.setattr(document_queue, "run_tick", tick)

    with pytest.raises(asyncio.CancelledError):
        await document_queue._loop(transcribe=world.transcribe, http_client=world.http_client)

    assert order == ["repair", "tick"]


async def test_a_repair_that_fails_does_not_stop_the_worker(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks: list[str] = []

    async def repair(_host: object) -> int:
        raise RuntimeError("fallo canario")

    async def tick(*_args: object) -> None:
        ticks.append("tick")
        raise asyncio.CancelledError

    monkeypatch.setattr(document_queue_store, "repair_stored", repair)
    monkeypatch.setattr(document_queue, "run_tick", tick)

    with pytest.raises(asyncio.CancelledError):
        await document_queue._loop(transcribe=world.transcribe, http_client=world.http_client)

    assert ticks == ["tick"]


async def test_without_a_ready_owner_nothing_is_stored_and_the_job_waits(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="server.memory.document_queue")
    job_id = await _approved(world, monkeypatch)

    await _tick(world, _DAY, 3)

    assert await _sources() == []
    assert await _state(job_id) == "approved"
    assert _original(world, job_id).exists()
    outcomes = [getattr(r, "outcome", None) for r in caplog.records if r.name.endswith("queue")]
    assert outcomes.count("no_owner") == 1  # said once, not every tick


# --- O7: a replacement stores the new source first, then deletes the old through the register -----


async def _version(
    world: _World,
    owner: int,
    monkeypatch: pytest.MonkeyPatch,
    *,
    old_level: document_store.DocumentLevel = "sensitive",
    level: document_store.DocumentLevel = "sensitive",
) -> tuple[int, int, bytes]:
    """An approved new version of a stored source (other bytes): the job, the old id, the bytes."""
    old = await _old_source(owner, sha="a" * 64, level=old_level)
    job_id = await _approved(world, monkeypatch, title="Informe viejo", level=level, replaces=old)
    return job_id, old, _original(world, job_id).read_bytes()


async def test_a_new_version_is_stored_first_and_the_old_one_is_deleted_through_the_register(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, data = await _version(world, owner, monkeypatch)
    order: list[str] = []

    def spy(name: str, real: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
        async def wrapper(*args: object, **kwargs: object) -> object:
            order.append(name)
            return await real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(
        document_queue_store, "insert_source", spy("store", document_queue_store.insert_source)
    )
    monkeypatch.setattr(document_queue_store, "forget", spy("forget", document_queue_store.forget))
    monkeypatch.setattr(document_queue_store, "finish", spy("finish", document_queue_store.finish))

    await _tick(world, _DAY)

    assert order == ["store", "forget", "finish"]
    ((new_id, _owner, title, level, *_rest),) = await _sources()
    assert new_id != old
    assert (title, level) == ("Informe viejo", "sensitive")
    assert _kept(world, data).read_bytes() == data
    lines = deletion_register._read(deletion_register.register_path())[0]
    assert [(line.deletion.kind.value, line.deletion.row_id) for line in lines] == [
        ("document", old)
    ]
    assert await _audit() == [
        ("add", "document", str(new_id), "applied", f"job:{job_id}"),
        ("delete", "document", str(old), "applied", f"job:{job_id}"),
    ]
    assert (await _row(job_id))[0] == "stored"


async def test_a_crash_between_the_new_source_and_the_deletion_of_the_old_is_repaired(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _version(world, owner, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> object:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "forget", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert {row[0] for row in await _sources()} >= {old}
    assert len(await _sources()) == 2

    assert await _restart(monkeypatch) == 1

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


async def test_a_crash_after_the_register_line_leaves_the_old_deleted_at_the_replay(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _version(world, owner, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError  # the line is on disk, the deletion never ran

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert len(await _sources()) == 2

    await _restart(monkeypatch)  # the replay applies the line, the repair finishes the job

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


async def test_a_replacement_whose_old_source_is_another_persons_is_refused_and_touches_nothing(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    stranger = await upsert_entity(name="Golondrina", type="person")
    theirs = await _old_source(stranger, sha="b" * 64)
    job_id = await _approved(world, monkeypatch, replaces=theirs)

    await _tick(world, _DAY)

    assert [row[0] for row in await _sources()] == [theirs]
    row = await _row(job_id)
    assert (row[0], row[5]) == ("refused", document_jobs.SOURCE_GONE)
    assert deletion_register._read(deletion_register.register_path())[0] == []
    assert await _audit() == []


async def test_a_source_deleted_after_the_approval_ends_the_job_that_would_replace_it(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner forgot the document: the job must not store its replacement as a new one."""
    old = await _old_source(owner, sha="a" * 64)
    job_id = await _approved(world, monkeypatch, replaces=old)
    await deletion_register.forget(
        [deletion_register.Deletion(deletion_register.DeletionKind.DOCUMENT, old)], now=_DAY
    )

    await _tick(world, _DAY)

    assert await _sources() == []
    assert (await _row(job_id))[0] == "cancelled"
    assert await _unit_count(job_id) == 0


async def test_a_replacement_never_weakens_the_level_of_what_it_replaces(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _version(world, owner, monkeypatch, old_level="sensitive", level="normal")

    await _tick(world, _DAY)

    ((_id, _owner, _title, level, *_rest),) = await _sources()
    assert level == "sensitive"


async def test_a_re_read_replaces_its_source_in_one_step_and_keeps_the_title_and_the_date(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same bytes cannot be stored twice, so the old row goes in the same transaction."""
    _use(monkeypatch, _Fake([_PAGE]))
    data = b"epicrisis canaria de una lectura vieja"
    old = await _old_source(owner, sha=_sha(data), title="Epicrisis vieja", level="sensitive")
    job_id = await _queue_job(world, data=data)
    await _tick(world, _DAY)
    await _approve(job_id, title="Epicrisis vieja", level="sensitive", day=_THE_DAY, replaces=old)

    await _tick(world, _DAY)

    ((new_id, _owner, title, level, _fmt, sha, day, version, *_rest),) = await _sources()
    assert new_id != old
    assert (title, level, sha, day) == ("Epicrisis vieja", "sensitive", _sha(data), "2026-03-03")
    assert version == document_store.current_pipeline_version()
    assert await _bodies(int(str(new_id))) == [
        "zzreceta tibia del canario.",
        "zzhorno tibio del canario.",
    ]
    assert _kept(world, data).read_bytes() == data
    assert (await _row(job_id))[0] == "stored"


async def test_a_crash_while_a_re_read_replaces_its_source_leaves_the_old_one_whole(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([_PAGE]))
    data = b"epicrisis canaria de una lectura vieja"
    old = await _old_source(owner, sha=_sha(data))
    job_id = await _queue_job(world, data=data)
    await _tick(world, _DAY)
    await _approve(job_id, title="Informe viejo", level="sensitive", replaces=old)

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert [row[0] for row in await _sources()] == [old]  # the new one was never committed

    await _restart(monkeypatch)  # the replay deletes the old one; the job still waits
    assert await _sources() == []
    assert await _state(job_id) == "approved"
    await _tick(world, _DAY)

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


# --- O11: our failures never refuse a job -----------------------------------------------------------


async def test_a_full_disk_at_the_move_leaves_the_job_approved_and_it_is_stored_once_later(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()
    calls: list[int] = []

    def full(_source: Path, _target: Path) -> None:
        calls.append(1)
        raise OSError(errno.ENOSPC, "disco lleno")

    with monkeypatch.context() as cut:
        cut.setattr(document_originals.os, "link", full)
        await _tick(world, _DAY, document_queue.MAX_RETRIES + 2)
        assert len(calls) == document_queue.MAX_RETRIES  # then parked for a bound
        assert await _state(job_id) == "approved"  # never refused
        assert len(await _sources()) == 1  # stored once, never again
        assert _original(world, job_id).read_bytes() == data

    later = _DAY + document_queue.PARK_FOR + timedelta(seconds=1)
    await _tick(world, later)

    assert (await _row(job_id))[0] == "stored"
    assert _kept(world, data).read_bytes() == data
    assert len(await _sources()) == 1
    assert len(await _audit()) == 1


# --- fix round: the claim, the duplicate that is not ours, the folder that stays -----------------


async def _claimed(job_id: int) -> bool:
    return bool((await _fetch("SELECT storing FROM document_jobs WHERE id = ?", job_id))[0][0])


async def _refused_with(job_id: int) -> tuple[str, object]:
    row = (await _fetch("SELECT state, refusal_reason FROM document_jobs WHERE id = ?", job_id))[0]
    return str(row[0]), row[1]


@pytest.mark.parametrize("reread", [False, True], ids=["new document", "re-read"])
async def test_a_cancel_after_the_store_claimed_the_job_is_refused_and_nothing_is_lost(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch, reread: bool
) -> None:
    """The window between the idle check and the register line is closed by a claim."""
    _use(monkeypatch, _Fake([_PAGE]))
    data = b"epicrisis canaria de una lectura vieja"
    old = await _old_source(owner, sha=_sha(data)) if reread else None
    job_id = await _queue_job(world, data=data)
    await _tick(world, _DAY)
    await _approve(job_id, title="Informe viejo", level="sensitive", replaces=old)
    cancels: list[str] = []

    async def cancel_in_the_window() -> None:
        try:
            await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)
        except document_jobs.JobStoringError as refused:
            cancels.append(str(refused))

    if reread:
        real_forget = document_queue_store.forget

        async def forget_after_a_cancel(*args: Any, **kwargs: Any) -> None:
            await cancel_in_the_window()  # the owner's cancel lands before the register line
            await real_forget(*args, **kwargs)

        monkeypatch.setattr(document_queue_store, "forget", forget_after_a_cancel)
    else:
        real_insert = document_queue_store._insert

        async def insert_after_a_cancel(*args: Any, **kwargs: Any) -> int:
            await cancel_in_the_window()  # the owner's cancel lands before the source is written
            return await real_insert(*args, **kwargs)

        monkeypatch.setattr(document_queue_store, "_insert", insert_after_a_cancel)

    await _tick(world, _DAY)

    assert cancels == ["the job is being stored"]
    assert (await _row(job_id))[0] == "stored"
    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert not await _claimed(job_id)  # the end clears the claim


async def test_a_cancel_before_the_claim_stores_nothing_and_the_old_source_stays(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, _Fake([_PAGE]))
    data = b"epicrisis canaria de una lectura vieja"
    old = await _old_source(owner, sha=_sha(data))
    job_id = await _queue_job(world, data=data)
    await _tick(world, _DAY)
    await _approve(job_id, title="Informe viejo", level="sensitive", replaces=old)
    real = document_queue_store.staged_units

    async def cancelled_while_the_text_is_cut(which: int) -> list[document_jobs.StagedUnit]:
        units = await real(which)
        await document_jobs.finish(which, JobState.CANCELLED)
        return units

    monkeypatch.setattr(document_queue_store, "staged_units", cancelled_while_the_text_is_cut)

    await _tick(world, _DAY)
    await _restart(monkeypatch)

    assert [row[0] for row in await _sources()] == [old]  # the replay deletes nothing
    assert (await _row(job_id))[0] == "cancelled"


async def test_a_failure_of_ours_before_the_write_releases_the_claim(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)

    async def full_disk(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.ENOSPC, "disco lleno")

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "insert_source", full_disk)
        await _tick(world, _DAY)
    assert await _state(job_id) == "approved"
    assert not await _claimed(job_id)  # nothing was stored: the owner may still cancel

    await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)

    assert await _sources() == []


async def test_a_job_stored_but_not_finished_stays_claimed_until_it_ends(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)

    def full(_source: Path, _target: Path) -> None:
        raise OSError(errno.ENOSPC, "disco lleno")

    with monkeypatch.context() as cut:
        cut.setattr(document_originals.os, "link", full)
        await _tick(world, _DAY)
    assert len(await _sources()) == 1  # stored, the original not kept yet

    assert await _claimed(job_id)
    with pytest.raises(document_jobs.JobStoringError):
        await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)


@pytest.mark.parametrize("ready_owner", [True, False], ids=["owner ready", "no ready owner"])
async def test_a_job_whose_source_is_stored_cannot_be_cancelled_after_the_start_up_release(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch, ready_owner: bool
) -> None:
    """The release clears the claim, but the job still names its source: a cancel is refused."""
    job_id = await _approved(world, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> None:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "_complete", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert len(await _sources()) == 1  # stored, the end of the job never reached
    if not ready_owner:
        monkeypatch.setattr(document_queue_store, "get_ready_owner", AsyncMock(return_value=None))

    assert await _restart(monkeypatch) == (1 if ready_owner else 0)
    if ready_owner:  # the repair finished the job: nothing is left to cancel
        assert await _state(job_id) == "stored"
        return
    assert not await _claimed(job_id)  # released at the start, as in a restart with no owner

    with pytest.raises(document_jobs.JobStoringError):
        await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)

    assert await _state(job_id) == "approved"
    assert len(await _sources()) == 1


async def test_a_claim_a_crash_left_is_cleared_at_the_next_start_and_the_job_is_stored(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    async with db.transaction() as conn:
        await conn.execute("UPDATE document_jobs SET storing = 1 WHERE id = ?", (job_id,))

    await _restart(monkeypatch)

    assert not await _claimed(job_id)
    await _tick(world, _DAY)
    assert (await _row(job_id))[0] == "stored"


async def test_a_source_with_the_jobs_bytes_that_the_job_did_not_write_refuses_it_untouched(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version job whose bytes got stored meanwhile (a ``docs add``): nothing is deleted."""
    x = await _old_source(owner, sha="a" * 64, title="Informe viejo", level="sensitive")
    job_id = await _approved(world, monkeypatch, replaces=x, level="sensitive", title="Nuevo")
    sha = _sha(_original(world, job_id).read_bytes())
    y = await _old_source(owner, sha=sha, title="Otro", level="normal")  # added meanwhile

    await _tick(world, _DAY)

    assert await _refused_with(job_id) == ("refused", document_jobs.DUPLICATE)
    assert [(row[0], row[2], row[3]) for row in await _sources()] == [
        (x, "Informe viejo", "sensitive"),
        (y, "Otro", "normal"),
    ]
    assert await _audit() == []
    assert await _unit_count(job_id) == 0
    assert not _queue_folder(world, job_id).exists()


async def test_a_job_without_a_replacement_whose_bytes_another_source_holds_is_a_duplicate(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    sha = _sha(_original(world, job_id).read_bytes())
    held = await _old_source(owner, sha=sha, title="Otro", level="normal")

    await _tick(world, _DAY)

    assert await _refused_with(job_id) == ("refused", document_jobs.DUPLICATE)
    assert [row[0] for row in await _sources()] == [held]
    assert await _audit() == []


async def test_the_repair_never_takes_another_sources_for_the_jobs_own(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    x = await _old_source(owner, sha="a" * 64, title="Informe viejo", level="sensitive")
    job_id = await _approved(world, monkeypatch, replaces=x, level="sensitive")
    sha = _sha(_original(world, job_id).read_bytes())
    y = await _old_source(owner, sha=sha, title="Otro", level="normal")

    assert await _restart(monkeypatch) == 0

    assert await _state(job_id) == "approved"
    assert [row[0] for row in await _sources()] == [x, y]
    assert await _audit() == []


async def test_a_stored_job_with_a_stuck_folder_ends_and_the_tidy_up_deletes_the_folder_later(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _approved(world, monkeypatch)
    real = document_queue.files.discard_job_folder
    monkeypatch.setattr(document_queue.files, "discard_job_folder", lambda _queue, _path: False)

    await _tick(world, _DAY)

    assert (await _row(job_id))[0] == "stored"  # never left approved with its text in the database
    assert await _unit_count(job_id) == 0
    assert _queue_folder(world, job_id).exists()

    monkeypatch.setattr(document_queue.files, "discard_job_folder", real)
    await _tick(world, _DAY)

    assert not _queue_folder(world, job_id).exists()


async def test_the_start_up_repair_sweeps_the_half_copies_of_a_crash(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = world.root / ORIGINALS_DIR
    folder.mkdir(parents=True)
    (folder / f".{_SHA}.tmp").write_bytes(_DATA[:5])

    await _restart(monkeypatch)

    assert list(folder.iterdir()) == []


async def test_a_crash_between_the_link_and_the_removal_is_repaired_without_losing_the_original(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job_id = await _approved(world, monkeypatch)
    data = _original(world, job_id).read_bytes()

    def power_cut(source: Path, target: Path, _sha256: str, _folder: Path) -> None:
        os.link(source, target)  # the kept name exists, the queue name is not removed yet
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_originals, "_link_into_place", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert _original(world, job_id).stat().st_nlink == 2
    caplog.set_level(logging.DEBUG)
    caplog.clear()

    assert await _restart(monkeypatch) == 1

    assert (await _row(job_id))[0] == "stored"
    assert _kept(world, data).read_bytes() == data
    assert _kept(world, data).stat().st_nlink == 1
    assert not _queue_folder(world, job_id).exists()
    assert [r for r in caplog.records if getattr(r, "outcome", None) == "original_lost"] == []


# --- O10: closed fields only ---------------------------------------------------------------------------


async def test_the_store_logs_and_audits_closed_fields_and_never_a_title_a_name_a_text_or_a_path(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    job_id = await _approved(world, monkeypatch, _PAGE_WITH_CODE, title="Epicrisis zzsecreta")
    caplog.clear()

    await _tick(world, _DAY)

    ours = [r for r in caplog.records if getattr(r, "event", None) == _EVENT]
    standard = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "request_id"}
    closed = {
        "event", "job_id", "state", "lane", "units_done", "units_total", "outcome", "reason",
        "error", "duration_ms", "format", "level", "from_state", "to_state",
    }  # fmt: skip
    assert ours
    for record in ours:
        assert set(vars(record)) - standard <= closed
    shown = " ".join(r.getMessage() + repr(vars(r)) for r in caplog.records)
    shown += repr(await _audit())
    for secret in ("Epicrisis zzsecreta", "informe-canario", "zzreceta", _CODE, str(world.root)):
        assert secret not in shown
    assert f"job:{job_id}" in shown


# --- Task 9: the original goes with its source, a forgotten source never comes back, and the
# --- claim outlives a register line that is already on disk --------------------------------------


def _put_original(world: _World, data: bytes, suffix: str = ".txt") -> Path:
    """An original kept earlier (what a past store left in ``originals/``)."""
    path = _kept(world, data, suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def _forget_source(source_id: int) -> None:
    await deletion_register.forget(
        [deletion_register.Deletion(deletion_register.DeletionKind.DOCUMENT, source_id)], now=_DAY
    )


async def _re_read(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int, bytes]:
    """An approved re-read of a stored source with the same bytes: job, old source, the bytes."""
    _use(monkeypatch, _Fake([_PAGE]))
    data = b"epicrisis canaria de una lectura vieja"
    old = await _old_source(owner, sha=_sha(data))
    job_id = await _queue_job(world, data=data)
    await _tick(world, _DAY)
    await _approve(job_id, title="Informe viejo", level="sensitive", replaces=old)
    return job_id, old, data


async def test_a_new_version_deletes_the_old_original_and_keeps_its_own(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, _old, data = await _version(world, owner, monkeypatch)
    old_original = _put_original(world, b"a" * 5)  # not the old source's hash: must stay
    own = world.root / ORIGINALS_DIR / ("a" * 64 + ".txt")
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_bytes(b"epicrisis vieja canaria")  # the old source's original

    await _tick(world, _DAY)

    assert (await _row(job_id))[0] == "stored"
    assert not own.exists()  # the replaced source's original went with it
    assert _kept(world, data).read_bytes() == data  # the new version's original is kept
    assert old_original.exists()  # a file no deleted source named is never swept


async def test_a_re_read_keeps_the_original_its_old_and_new_sources_share(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, data = await _re_read(world, owner, monkeypatch)
    shared = _put_original(world, data)

    await _tick(world, _DAY)

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"
    assert shared.read_bytes() == data  # the new source reads the file the old one read
    await deletion_register.replay_register()  # a later start does not take it either
    assert shared.read_bytes() == data


async def test_a_re_read_of_a_forgotten_source_cannot_bring_it_back(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _re_read(world, owner, monkeypatch)
    await _forget_source(old)

    await _tick(world, _DAY)
    await _restart(monkeypatch)
    await _tick(world, _DAY)

    assert await _sources() == []
    assert (await _row(job_id))[0] == "cancelled"
    assert await _unit_count(job_id) == 0


async def test_a_job_stored_but_not_completed_is_not_stored_again_after_its_source_is_deleted(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash left the job approved with its source written; the owner then deletes that source."""
    job_id = await _approved(world, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> None:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "_complete", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    ((stored_id, *_rest),) = await _sources()
    assert await document_jobs.stored_source_id(job_id) == stored_id

    await _forget_source(int(str(stored_id)))
    await _restart(monkeypatch)
    await _tick(world, _DAY)

    assert await _sources() == []  # the deletion is not undone
    assert (await _row(job_id))[0] == "cancelled"


async def test_the_replay_runs_before_the_claims_are_cleared_so_the_job_that_made_the_line_lives(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line is on disk, the transaction never ran: both orders of the start-up, side by side."""
    job_id, old, _data = await _re_read(world, owner, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    assert await _claimed(job_id)

    # The order the lifespan keeps: replay (the claim is still there), then the repair.
    await deletion_register.replay_register()
    assert await _sources() == []  # the old source is gone
    assert (await _state(job_id), await _claimed(job_id)) == ("approved", True)
    await document_queue_store.release_store_claims()
    await _tick(world, _DAY)

    ((new_id, *_rest),) = await _sources()  # after the restart the new version is stored
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


async def test_clearing_the_claims_first_would_end_the_job_and_lose_both_versions(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the lifespan replays the register before the queue's repair runs (pinned below)."""
    job_id, _old, _data = await _re_read(world, owner, monkeypatch)

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)

    await document_queue_store.release_store_claims()  # the wrong order
    await deletion_register.replay_register()

    assert await _sources() == []
    assert (await _row(job_id))[0] == "cancelled"  # the job and the old source: both gone


def test_the_lifespan_replays_the_register_before_it_starts_the_queue() -> None:
    main = (Path(__file__).parents[2] / "server" / "src" / "server" / "main.py").read_text(
        encoding="utf-8"
    )
    replay, start = main.index("deletion_register.replay_register()"), main.index("start_queue(")
    assert replay < start  # the queue's first act is the repair that clears the claims


async def test_a_failure_after_the_register_line_keeps_the_re_read_claimed_and_stores_it_later(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _re_read(world, owner, monkeypatch)

    async def full_disk(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.ENOSPC, "disco lleno")

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", full_disk)
        await _tick(world, _DAY)
    assert (await _state(job_id), await _claimed(job_id)) == ("approved", True)
    with pytest.raises(document_jobs.JobStoringError):  # a cancel now would lose the old source
        await document_jobs.finish(job_id, JobState.CANCELLED, checkpoint=False)

    await _tick(world, _DAY)  # the line is applied by this store's own forget

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


async def test_a_refusal_after_the_register_line_never_refuses_the_job(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _re_read(world, owner, monkeypatch)

    async def exists(*_args: object, **_kwargs: object) -> int:
        raise document_store.DocumentExistsError  # raised inside the register's transaction

    with monkeypatch.context() as cut:
        cut.setattr(document_queue_store, "insert_source", exists)
        await _tick(world, _DAY)
    assert (await _state(job_id), await _claimed(job_id)) == ("approved", True)
    assert [row[0] for row in await _sources()] == [old]  # rolled back; the line is promised

    await _tick(world, _DAY)

    ((new_id, *_rest),) = await _sources()
    assert new_id != old
    assert (await _row(job_id))[0] == "stored"


async def test_a_failure_before_the_register_line_releases_the_claim(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id, old, _data = await _re_read(world, owner, monkeypatch)

    async def refused(*_args: object, **_kwargs: object) -> None:
        raise BrainMemoryError("deletion refused by a foreign key: nothing was deleted")

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_probe", refused)
        await _tick(world, _DAY)

    assert (await _state(job_id), await _claimed(job_id)) == ("approved", False)
    assert [row[0] for row in await _sources()] == [old]
    assert deletion_register._read(deletion_register.register_path())[0] == []


async def test_a_re_read_cut_at_the_replay_keeps_the_level_the_review_approved(
    world: _World, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F7: after the replay the job no longer names what it replaces, so the approved level counts.

    The review writes the stricter of the stored level and the job's
    (``test_a_re_read_takes_the_stricter_level_and_says_it_before_si``), so a re-read of a
    ``sensitive`` document is approved ``sensitive`` and comes back ``sensitive`` after the cut.
    """
    job_id, old, _data = await _re_read(world, owner, monkeypatch)  # old is sensitive, approved too

    async def power_cut(*_args: object, **_kwargs: object) -> int:
        raise _PowerCutError

    with monkeypatch.context() as cut:
        cut.setattr(deletion_register, "_apply_lines", power_cut)
        with pytest.raises(_PowerCutError):
            await _tick(world, _DAY)
    await _restart(monkeypatch)  # replay, then the repair that clears the claim
    assert (await _row(job_id))[0] == "approved"
    assert (await _fetch("SELECT replaces_source_id FROM document_jobs WHERE id = ?", job_id))[0][
        0
    ] is None  # SET NULL: the review's old source is gone

    await _tick(world, _DAY)

    ((new_id, _owner, _title, level, *_rest),) = await _sources()
    assert new_id != old
    assert level == "sensitive"
