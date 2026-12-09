"""The check of a queued original before the child opens it (Plan 0093 Task 5).

``document_queue_files.check_original`` looks at ``queue/<job id>/original.*`` with real files in a
temporary folder: a plain file with one name, still the gate's kind of file, hashing to what the
job says; hashed once and then only looked at by ``lstat``. Every name and text is an invented
canary.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from server.memory import document_gate, document_inbox, document_jobs, document_queue_files
from server.memory.document_jobs import DocumentJob, JobState, Lane
from server.memory.document_queue_files import Original, OriginalRefusedError, check_original

if TYPE_CHECKING:
    from server.memory.document_gate import DocumentFileFormat

pytestmark = pytest.mark.integration

_DATA = b"contenido canario del original"
_PDF = b"%PDF-1.4 canario"


def _job(
    data: bytes = _DATA, *, job_id: int = 7, stored: DocumentFileFormat = "txt"
) -> DocumentJob:
    return DocumentJob(
        id=job_id,
        file_sha256=hashlib.sha256(data).hexdigest(),
        file_name="informe-canario.txt",
        format=stored,
        lane=Lane.LIGHT,
        suggested_level="normal",
        state=JobState.READING,
        units_total=0,
        units_done=0,
        unit_failures=0,
        refusal_reason=None,
        replaces_source_id=None,
        title=None,
        level=None,
        document_date=None,
    )


def _queued(root: Path, data: bytes = _DATA, suffix: str = ".txt", job_id: int = 7) -> Path:
    folder = root / document_queue_files.QUEUE_DIR / str(job_id)
    folder.mkdir(parents=True)
    path = folder / f"{document_queue_files.ORIGINAL_STEM}{suffix}"
    path.write_bytes(data)
    return path


def _reason(root: Path, job: DocumentJob, known: Original | None = None) -> str:
    with pytest.raises(OriginalRefusedError) as raised:
        check_original(root, job, known)
    return raised.value.reason


def test_the_queue_looks_where_and_for_the_name_the_intake_leaves_a_file() -> None:
    assert document_queue_files.ORIGINAL_STEM == document_inbox._QUEUED_NAME
    assert document_queue_files.QUEUE_DIR == document_inbox._QUEUE_DIR


def test_a_plain_file_that_hashes_to_the_job_passes_with_its_rule_and_signature(
    tmp_path: Path,
) -> None:
    path = _queued(tmp_path)

    original = check_original(tmp_path, _job(), None)

    assert original.path == path
    assert original.rule.stored == "txt"
    assert original.signature == (len(_DATA), path.stat().st_mtime_ns, path.stat().st_ino)
    assert str(path) not in repr(original)  # a path is never shown


def test_a_missing_folder_or_file_is_original_missing(tmp_path: Path) -> None:
    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_MISSING  # no queue folder at all
    path = _queued(tmp_path)
    path.unlink()

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_MISSING  # a folder with no file


def test_a_file_that_vanishes_between_the_listing_and_the_look_is_original_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _queued(tmp_path)
    real = Path.lstat

    def gone(self: Path, *, follow_symlinks: bool = False) -> os.stat_result:
        if self == path:
            raise FileNotFoundError
        return real(self)

    monkeypatch.setattr(Path, "lstat", gone)

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_MISSING


def test_another_hash_is_original_changed(tmp_path: Path) -> None:
    _queued(tmp_path, b"otro contenido canario")

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED


def test_a_second_file_in_the_folder_is_original_changed(tmp_path: Path) -> None:
    path = _queued(tmp_path)
    (path.parent / "original.copia.txt").write_bytes(_DATA)

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED


def test_a_second_name_for_the_file_is_original_changed(tmp_path: Path) -> None:
    path = _queued(tmp_path)
    os.link(path, tmp_path / "alias-canario.txt")

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED


def test_a_link_is_original_changed(tmp_path: Path) -> None:
    path = _queued(tmp_path)
    target = tmp_path / "destino-canario.txt"
    target.write_bytes(_DATA)
    path.unlink()
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("this machine may not make symbolic links")

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED
    assert target.read_bytes() == _DATA


def test_a_job_folder_that_is_a_link_is_original_changed(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "original.txt").write_bytes(_DATA)
    queue = tmp_path / document_queue_files.QUEUE_DIR
    queue.mkdir()
    try:
        (queue / "7").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this machine may not make symbolic links")

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED


def test_the_gate_runs_again_and_its_reason_is_the_refusal(tmp_path: Path) -> None:
    data = b"este PDF falso no empieza con la firma de un PDF"
    _queued(tmp_path, data, ".pdf")

    reason = _reason(tmp_path, _job(data, stored="pdf"))

    assert reason == document_gate.NOT_WHAT_IT_SAYS


def test_a_file_of_another_format_than_the_job_is_original_changed(tmp_path: Path) -> None:
    _queued(tmp_path, _PDF, ".pdf")

    assert _reason(tmp_path, _job(_PDF, stored="txt")) == document_jobs.ORIGINAL_CHANGED


def test_a_file_that_moves_while_it_is_hashed_is_original_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _queued(tmp_path)
    real = document_queue_files.files.sha256_of

    def rewriting(target: Path) -> str:
        digest = real(target)
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        return digest

    monkeypatch.setattr(document_queue_files.files, "sha256_of", rewriting)

    assert _reason(tmp_path, _job()) == document_jobs.ORIGINAL_CHANGED
    assert path.exists()


def test_the_file_is_hashed_once_and_then_only_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _queued(tmp_path)
    hashed: list[Path] = []
    real = document_queue_files.files.sha256_of

    def counting(target: Path) -> str:
        hashed.append(target)
        return real(target)

    monkeypatch.setattr(document_queue_files.files, "sha256_of", counting)

    first = check_original(tmp_path, _job(), None)
    again = check_original(tmp_path, _job(), first)

    assert again is first
    assert hashed == [path]  # two looks, one hash
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))

    check_original(tmp_path, _job(), first)  # the entry changed: checked in full again

    assert len(hashed) == 2


def test_an_error_that_is_the_machines_is_not_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _queued(tmp_path)

    def broken(_target: Path) -> str:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(document_queue_files.files, "sha256_of", broken)

    with pytest.raises(OSError, match="denied"):
        check_original(tmp_path, _job(), None)
