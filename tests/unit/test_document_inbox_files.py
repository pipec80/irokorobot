"""The safe filesystem steps of the document inbox (Plan 0093 Task 2, T1 to T5, round 4).

Canary files in a temporary folder only. The end-to-end junction cases live in
``tests/integration/test_document_inbox.py``; here a junction is made with ``cmd /c mklink /J``.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from server.memory import document_inbox_files as files

if TYPE_CHECKING:
    import os
    from pathlib import Path

pytestmark = pytest.mark.unit

_TEXT = b"epicrisis canaria, texto de la pagina uno"
_WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
_SHARE_ALL = 7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_READ_WRITE = 0xC0000000  # GENERIC_READ | GENERIC_WRITE
_REPARSE = 0x400


def _stat(mode: int, nlink: int = 1, attributes: int = 0) -> SimpleNamespace:
    """A stand-in for ``os.stat_result`` with the three fields the checks read."""
    return SimpleNamespace(st_mode=mode, st_nlink=nlink, st_file_attributes=attributes)


def _fake(info: SimpleNamespace) -> os.stat_result:
    # The functions only read three attributes, which the stand-in has; ``os.stat_result`` cannot be
    # built with them by hand.
    return info  # type: ignore[return-value]  # a stat look-alike


def test_t1_only_a_regular_file_with_one_name_and_no_reparse_point_is_plain() -> None:
    assert files.is_plain_file(_fake(_stat(0o100644)))
    for other in (
        _stat(0o120777),  # a symbolic link
        _stat(0o100644, attributes=_REPARSE),  # a reparse point
        _stat(0o100644, nlink=2),  # a hard link
        _stat(0o040755),  # a folder
    ):
        assert not files.is_plain_file(_fake(other))


def test_t1_a_real_folder_is_plain_and_a_file_or_a_missing_path_is_not(tmp_path: Path) -> None:
    folder = tmp_path / "carpeta"
    folder.mkdir()
    (tmp_path / "archivo.txt").write_bytes(_TEXT)

    assert files.is_plain_dir(folder)
    assert not files.is_plain_dir(tmp_path / "archivo.txt")
    assert not files.is_plain_dir(tmp_path / "no-existe")


def test_t1_a_symbolic_link_to_a_folder_is_not_a_plain_folder(tmp_path: Path) -> None:
    target = tmp_path / "ajena"
    target.mkdir()
    link = tmp_path / "enlace"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test create a symbolic link")

    assert not files.is_plain_dir(link)


def test_t2_the_hash_is_read_in_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "grande.bin"
    path.write_bytes(_TEXT * 5)
    monkeypatch.setattr(files, "_HASH_CHUNK", 7)

    assert files.sha256_of(path) == hashlib.sha256(_TEXT * 5).hexdigest()


def test_t4_the_stored_name_is_cleaned_and_capped() -> None:
    hostile = "informe\x00\n\x07 canario\u202e   " + "x" * 400 + ".txt"

    cleaned = files.clean_name(hostile)

    assert len(cleaned) == files.MAX_NAME_CHARS
    assert cleaned.startswith("informe canario")
    assert not any(ord(char) < 32 or char == "\u202e" for char in cleaned)
    assert files.clean_name("\x00\x01") == files.FALLBACK_NAME


@pytest.mark.parametrize(
    "raw, kept",
    [
        (".PDF", ".pdf"),
        (".txt", ".txt"),
        (".tar gz", ""),
        ("." + "a" * 40, ""),
        (".p\u202edf", ""),
        ("", ""),
    ],
)
def test_t4_only_a_short_plain_suffix_reaches_the_queued_name(raw: str, kept: str) -> None:
    assert files.safe_suffix(raw) == kept


def _queue(tmp_path: Path) -> Path:
    queue = tmp_path / "documents" / "queue"
    queue.mkdir(parents=True)
    return queue


def _junction(link: Path, target: Path) -> None:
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
    victim = base / "ajena"
    (victim / "sub").mkdir(parents=True)
    (victim / "mis-notas.txt").write_bytes(_TEXT)
    (victim / "sub" / "otra.txt").write_bytes(_TEXT)
    return victim


_BOTH = pytest.mark.parametrize("discard", [files.discard_staged, files.discard_job_folder])


@_BOTH
def test_t5_nothing_outside_the_queue_is_ever_deleted(tmp_path: Path, discard: object) -> None:
    queue = _queue(tmp_path)
    outside = tmp_path / "inbox" / "normal"
    outside.mkdir(parents=True)
    keep = outside / "intacto.txt"
    keep.write_bytes(_TEXT)
    sneaky = queue / ".." / "inbox" / "normal" / "intacto.txt"

    assert not discard(queue, keep)  # type: ignore[operator]  # either of the two functions
    assert not discard(queue, sneaky)  # type: ignore[operator]  # as above
    assert not discard(queue, outside)  # type: ignore[operator]  # as above

    assert keep.read_bytes() == _TEXT


@_BOTH
@pytest.mark.parametrize("last", ["..", ".", ""])
def test_t5_the_queue_itself_and_its_dot_forms_are_refused(
    tmp_path: Path, discard: object, last: str
) -> None:
    queue = _queue(tmp_path)
    (queue.parent / "inbox").mkdir()
    (queue.parent / "inbox" / "intacto.txt").write_bytes(_TEXT)
    path = queue / last if last else queue

    assert not discard(queue, path)  # type: ignore[operator]  # either of the two functions

    assert (queue.parent / "inbox" / "intacto.txt").read_bytes() == _TEXT
    assert queue.is_dir()


@_BOTH
def test_t5_only_a_direct_child_of_the_queue_is_deleted(tmp_path: Path, discard: object) -> None:
    queue = _queue(tmp_path)
    (queue / "7").mkdir()
    nested = queue / "7" / "original.txt"
    nested.write_bytes(_TEXT)

    assert not discard(queue, nested)  # type: ignore[operator]  # either of the two functions

    assert nested.exists()


@_BOTH
def test_t5_a_missing_entry_counts_as_gone(tmp_path: Path, discard: object) -> None:
    queue = _queue(tmp_path)

    assert discard(queue, queue / ".staging-nada.txt")  # type: ignore[operator]  # as above


@_BOTH
def test_t5_a_queue_that_is_not_a_real_folder_deletes_nothing(
    tmp_path: Path, discard: object
) -> None:
    real = _queue(tmp_path)
    (real / ".staging-a.txt").write_bytes(_TEXT)
    link = tmp_path / "enlace"
    _junction(link, real)

    assert not discard(link, link / ".staging-a.txt")  # type: ignore[operator]  # as above

    assert (real / ".staging-a.txt").read_bytes() == _TEXT


@_BOTH
def test_t5_a_file_symbolic_link_is_removed_and_its_target_is_untouched(
    tmp_path: Path, discard: object
) -> None:
    queue = _queue(tmp_path)
    target = tmp_path / "ajeno.txt"
    target.write_bytes(_TEXT)
    link = queue / ".staging-aaaa.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let the test create a symbolic link")

    assert discard(queue, link)  # type: ignore[operator]  # either of the two functions

    assert not link.is_symlink()
    assert target.read_bytes() == _TEXT


@_BOTH
def test_t5_a_junction_is_removed_as_an_entry_and_its_target_is_untouched(
    tmp_path: Path, discard: object
) -> None:
    queue = _queue(tmp_path)
    victim = _victim(tmp_path)
    _junction(queue / ".staging-aaaa", victim)

    assert discard(queue, queue / ".staging-aaaa")  # type: ignore[operator]  # as above

    assert not (queue / ".staging-aaaa").exists()
    assert (victim / "sub" / "otra.txt").read_bytes() == _TEXT


def test_r2_a_staged_empty_folder_goes_and_a_non_empty_one_is_never_walked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    (queue / ".staging-vacia").mkdir()
    full = queue / ".staging-llena"
    full.mkdir()
    (full / "x.txt").write_bytes(_TEXT)
    victim = _victim(tmp_path)
    _junction(full / "enlace", victim)

    def never(self: Path) -> object:
        raise AssertionError("a staged entry must never be listed")

    monkeypatch.setattr(type(queue), "iterdir", never)

    assert files.discard_staged(queue, queue / ".staging-vacia")
    assert not files.discard_staged(queue, full)

    assert not (queue / ".staging-vacia").exists()
    assert (full / "x.txt").read_bytes() == _TEXT
    assert (victim / "sub" / "otra.txt").read_bytes() == _TEXT


def test_t5_a_job_folder_is_deleted_with_what_it_holds(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    folder = queue / "7"
    (folder / "sub" / "mas").mkdir(parents=True)
    (folder / "original.txt").write_bytes(_TEXT)
    (folder / "sub" / "mas" / "otro.txt").write_bytes(_TEXT)

    assert files.discard_job_folder(queue, folder)

    assert not folder.exists()
    assert queue.is_dir()


def test_t5_a_junction_inside_a_job_folder_is_removed_without_listing_its_target(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path)
    victim = _victim(tmp_path)
    (queue / "7").mkdir()
    _junction(queue / "7" / "enlace", victim)

    assert files.discard_job_folder(queue, queue / "7")

    assert not (queue / "7").exists()
    assert (victim / "sub" / "otra.txt").read_bytes() == _TEXT


def test_t5_a_folder_nested_deeper_than_the_cap_is_left_and_reported(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    deep = queue / "7"
    for level in range(20):
        deep = deep / f"n{level}"
    deep.mkdir(parents=True)

    assert not files.discard_job_folder(queue, queue / "7")

    assert (queue / "7").exists()


def test_h3_a_folder_is_plain_absent_or_an_error_never_followed(tmp_path: Path) -> None:
    folder = tmp_path / "7"
    assert files.plain_dir_or_absent(folder) is False  # nothing there yet
    folder.mkdir()
    assert files.plain_dir_or_absent(folder) is True
    (tmp_path / "8").write_bytes(_TEXT)

    with pytest.raises(files.NotPlainFolderError):
        files.plain_dir_or_absent(tmp_path / "8")  # a file in the place of a folder


def test_h3_a_junction_in_place_of_a_folder_is_not_plain(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    _junction(tmp_path / "7", victim)

    with pytest.raises(files.NotPlainFolderError):
        files.plain_dir_or_absent(tmp_path / "7")


def test_h4_an_empty_job_folder_is_removed(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    (queue / "7").mkdir()

    assert files.discard_empty_job_folder(queue, queue / "7")

    assert not (queue / "7").exists()


def test_h4_a_job_folder_with_anything_in_it_is_left_alone(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    (queue / "7").mkdir()
    (queue / "7" / "original.txt").write_bytes(_TEXT)

    assert not files.discard_empty_job_folder(queue, queue / "7")

    assert (queue / "7" / "original.txt").read_bytes() == _TEXT


def test_h4_a_missing_job_folder_counts_as_gone(tmp_path: Path) -> None:
    assert files.discard_empty_job_folder(_queue(tmp_path), tmp_path / "documents" / "queue" / "7")


def test_h4_a_file_or_a_junction_in_the_place_of_the_folder_is_removed_as_an_entry(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path)
    victim = _victim(tmp_path)
    (queue / "7").write_bytes(_TEXT)
    assert files.discard_empty_job_folder(queue, queue / "7")
    assert not (queue / "7").exists()

    _junction(queue / "8", victim)
    assert files.discard_empty_job_folder(queue, queue / "8")

    assert not (queue / "8").exists()
    assert (victim / "sub" / "otra.txt").read_bytes() == _TEXT


def test_n1_a_staged_file_goes_back_to_the_path_it_came_from(tmp_path: Path) -> None:
    staged = tmp_path / ".staging-a.txt"
    staged.write_bytes(_TEXT)
    original = tmp_path / "informe.txt"

    assert files.restore(staged, original)

    assert original.read_bytes() == _TEXT
    assert not staged.exists()


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_n1_nothing_that_has_the_name_is_ever_replaced(tmp_path: Path, kind: str) -> None:
    staged = tmp_path / ".staging-a.txt"
    staged.write_bytes(_TEXT)
    original = tmp_path / "informe.txt"
    if kind == "file":
        original.write_bytes(b"another copy")
    else:
        original.mkdir()

    assert not files.restore(staged, original)

    assert staged.read_bytes() == _TEXT
    assert original.read_bytes() == b"another copy" if kind == "file" else original.is_dir()


def test_n1_a_missing_staged_file_is_not_restored(tmp_path: Path) -> None:
    assert not files.restore(tmp_path / ".staging-nada.txt", tmp_path / "informe.txt")


def test_t3_hold_does_nothing_where_a_rename_does_not_care(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows enforces the hold; see the next tests")
    path = tmp_path / "a.txt"
    path.write_bytes(_TEXT)

    held = files.hold(path)
    held.close()

    path.rename(tmp_path / "b.txt")


@_WINDOWS_ONLY
def test_r3_a_hold_denies_writers_renames_and_deletes_until_it_is_closed(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(_TEXT)

    held = files.hold(path)
    try:
        assert path.read_bytes() == _TEXT  # reading stays possible: the hash and the gate
        with pytest.raises(PermissionError):
            path.open("ab").close()
        with pytest.raises(PermissionError):
            path.rename(tmp_path / "b.txt")
        with pytest.raises(PermissionError):
            path.unlink()
    finally:
        held.close()
        held.close()  # closing twice is harmless

    path.rename(tmp_path / "c.txt")  # nobody holds it now


@_WINDOWS_ONLY
def test_t3_a_writer_that_allows_rename_and_delete_is_a_sharing_violation(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(_TEXT)
    handle = files.open_handle(path, _READ_WRITE, _SHARE_ALL)
    try:
        with pytest.raises(files.FileInUseError):
            files.hold(path)
        moved = tmp_path / "b.txt"
        path.rename(moved)  # the rename alone does not notice the other handle
        with pytest.raises(files.FileInUseError):
            files.hold(moved)
    finally:
        files.close_handle(handle)

    files.hold(moved).close()


@_WINDOWS_ONLY
def test_m_r2_only_a_sharing_violation_is_in_use_any_other_error_is_a_plain_oserror(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "carpeta"
    folder.mkdir()

    for path in (folder, tmp_path / "no-existe.txt"):
        with pytest.raises(OSError, match=r".+") as caught:
            files.hold(path)
        assert not isinstance(caught.value, files.FileInUseError)


@_WINDOWS_ONLY
def test_n2_the_kernel32_prototypes_are_built_once() -> None:
    assert files._kernel32() is files._kernel32()
