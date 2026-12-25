"""The progress file of a restore: trusted only as far as it can be checked (Plan 0097).

The real engine over a temporary home; only restic is a stand-in. Canaries only.
"""

from __future__ import annotations

from contextlib import closing
import json
import shutil
import sqlite3
from typing import TYPE_CHECKING

import pytest
from server.backup import restore as engine, restore_moves
from server.exceptions import BackupError, BackupFailure
from server.settings import settings

from server import db
from tests.integration.test_restore import _Cut, _cut_restore, _fail_with, _nothing, _Scissors
from tests.support.restore_home import (
    LATER,
    Household,
    back_up,
    data_tree,
    opened_household,
    tree,
    without_fetched,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.integration


@pytest.fixture
async def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Household]:
    """A home that was backed up and has the server stopped."""
    async with opened_household(tmp_path, monkeypatch) as seeded:
        await back_up()
        await db.close_db()
        yield seeded


async def _cut(monkeypatch: pytest.MonkeyPatch, *, moving: bool) -> None:
    """A restore that dies: between two moves, or once the snapshot is in place."""
    async with engine.restore_session():
        prepared = await engine.prepare_restore("latest", now=LATER)
        with monkeypatch.context() as patch:
            patch.setattr(engine, "_put_back", _nothing)
            if moving:
                _Scissors(patch, at=2)  # the list is written and the database is aside
            else:
                patch.setattr(db, "run_migrations", _fail_with(_Cut()))
            with pytest.raises(_Cut):
                await engine.apply_restore(prepared, actor_label="canario", now=LATER)
    await db.close_db()


def _aside() -> Path:
    [aside] = (settings.brain_db_path.parent / "backups").glob("before-restore-*")
    return aside


async def _refused_as_stuck() -> None:
    before = data_tree()

    with pytest.raises(BackupError) as refused:
        await engine.undo_cut_restore()

    assert refused.value.reason is BackupFailure.RESTORE_STUCK
    assert data_tree() == before
    assert restore_moves.pending()
    said = engine.start_refusal()
    assert said is not None
    assert "backups/before-restore-" in said
    assert "No borres" in said
    assert "Si guardas los documentos en otro disco, conéctalo y vuelve a intentarlo." in said


# --- what a rerun cannot finish -------------------------------------------------------------------


@pytest.mark.parametrize(
    "what", ["a place is occupied", "the set-aside folder is gone", "half a progress file"]
)
async def test_what_cannot_be_finished_says_where_the_data_is(
    household: Household, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    await _cut(monkeypatch, moving=what == "a place is occupied")
    if what == "a place is occupied":
        settings.brain_db_path.write_bytes(b"zz-canary-somebody-else")
    elif what == "the set-aside folder is gone":
        shutil.rmtree(_aside())
    else:
        restore_moves.progress_path().write_bytes(b'{"phase": "placing"')

    await _refused_as_stuck()


async def test_a_cut_that_can_be_finished_asks_for_the_command_again(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cut(monkeypatch, moving=False)

    assert engine.start_refusal() == engine.RESTORE_PENDING


@pytest.mark.parametrize("moving", [True, False])
async def test_an_unplugged_documents_drive_can_be_tried_again(
    household: Household, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moving: bool
) -> None:
    monkeypatch.setattr(restore_moves, "_same_volume", lambda *_: False)
    before = without_fetched()
    await _cut(monkeypatch, moving=moving)
    unplugged = tmp_path / "unplugged"
    settings.documents_dir.rename(unplugged)

    await _refused_as_stuck()

    unplugged.rename(settings.documents_dir)  # plugged in again
    await engine.undo_cut_restore()
    assert without_fetched() == before


# --- an edited list, or a copied data folder ------------------------------------------------------

_EDITS: dict[str, dict[str, object]] = {
    "a folder outside": {"folder": "../../outside"},
    "an absolute folder": {"folder": "OUTSIDE"},
    "documents outside": {"documents_folder": "../outside"},
    "another name": {"folder": "before-restore-mine"},
    "an unknown entry": {"existed": ["database", "OUTSIDE"]},
    "an entry twice": {"existed": ["database", "database"]},
    "an extra key": {"moves": []},
    "a word for a truth": {"new_register": "yes"},
    "an unknown phase": {"phase": "removing"},
}


@pytest.mark.parametrize("edit", list(_EDITS.values()), ids=list(_EDITS))
async def test_an_edited_progress_file_is_refused_whole(
    household: Household,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    edit: dict[str, object],
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"zz-canary-outside")
    await _cut(monkeypatch, moving=False)
    listed = json.loads(restore_moves.progress_path().read_text(encoding="utf-8"))
    edited = json.dumps({**listed, **edit}).replace("OUTSIDE", outside.as_posix())
    restore_moves.progress_path().write_text(edited, encoding="utf-8")
    untouched = tree(outside)

    await _refused_as_stuck()

    assert tree(outside) == untouched


async def test_a_list_of_paths_is_never_followed(household: Household, tmp_path: Path) -> None:
    victim = tmp_path / "outside.txt"
    victim.write_bytes(b"zz-canary-outside")
    listed = {
        "phase": "placing",
        "moves": [{"place": str(victim), "aside": None, "existed": False}],
        "folders": [],
    }
    restore_moves.progress_path().write_text(json.dumps(listed), encoding="utf-8")

    await _refused_as_stuck()

    assert victim.read_bytes() == b"zz-canary-outside"


def _point_at(data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "brain_db_path", data / settings.brain_db_path.name)
    monkeypatch.setattr(settings, "documents_dir", data / "documents")


@pytest.mark.parametrize("moving", [True, False])
async def test_a_copied_data_folder_is_undone_in_the_copy_only(
    household: Household, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moving: bool
) -> None:
    before = {
        path.removeprefix(str(settings.brain_db_path.parent)): data
        for path, data in data_tree().items()
    }
    await _cut(monkeypatch, moving=moving)
    original = settings.brain_db_path.parent
    left = tree(original)
    copy = tmp_path / "copy"
    shutil.copytree(original, copy, ignore=shutil.ignore_patterns("backup.lock*", "restoring"))
    _point_at(copy, monkeypatch)

    await engine.undo_cut_restore()

    assert tree(original) == left
    assert {
        path.removeprefix(str(copy)): data for path, data in without_fetched().items()
    } == before


@pytest.mark.parametrize("moving", [True, False])
async def test_a_copy_without_the_set_aside_data_keeps_its_progress(
    household: Household, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moving: bool
) -> None:
    await _cut(monkeypatch, moving=moving)
    original = settings.brain_db_path.parent
    left = tree(original)
    copy = tmp_path / "copy"
    shutil.copytree(original, copy, ignore=shutil.ignore_patterns("backups"))
    _point_at(copy, monkeypatch)

    await _refused_as_stuck()

    assert tree(original) == left


@pytest.mark.parametrize("moving", [True, False])
async def test_a_documents_folder_changed_since_the_cut_is_never_touched(
    household: Household, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moving: bool
) -> None:
    await _cut(monkeypatch, moving=moving)
    another = tmp_path / "another-documents"
    (another / "originals").mkdir(parents=True)
    (another / "originals" / "keep.txt").write_bytes(b"zz-canary-another")
    untouched = tree(another)
    monkeypatch.setattr(settings, "documents_dir", another)

    await _refused_as_stuck()

    assert tree(another) == untouched


# --- a log that was never folded in ---------------------------------------------------------------


def _leave_a_log() -> None:
    """A committed write that is only in ``-wal``, as a killed process leaves it."""
    with closing(sqlite3.connect(settings.brain_db_path, isolation_level=None)) as connection:
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('zz_canary', 'x')")
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)


def _data_and_log() -> dict[str, bytes | None]:
    """Everything but the fetched copy and ``-shm``, which SQLite rebuilds from the log."""
    return {path: data for path, data in without_fetched().items() if not path.endswith("-shm")}


@pytest.mark.parametrize("same_volume", [True, False])
async def test_a_cut_at_each_step_gives_the_log_back(
    household: Household, monkeypatch: pytest.MonkeyPatch, same_volume: bool
) -> None:
    _leave_a_log()
    log = settings.brain_db_path.with_name(settings.brain_db_path.name + "-wal")
    assert log.stat().st_size > 0
    monkeypatch.setattr(restore_moves, "_same_volume", lambda *_: same_volume)
    before = _data_and_log()
    cuts = 0
    async with engine.restore_session():
        while True:
            prepared = await engine.prepare_restore("latest", now=LATER)
            if not await _cut_restore(prepared, monkeypatch, at=cuts):
                break
            await engine.undo_cut_restore()
            assert _data_and_log() == before, f"cut at step {cuts}"
            cuts += 1

    assert cuts >= 12
    assert not restore_moves.pending()
