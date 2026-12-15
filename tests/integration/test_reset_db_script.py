"""The database resolution and the backup copy of `scripts/reset_db.ps1` (Plan 0071, ADR 0024 dec. 13).

The script itself deletes a database, so these tests never run it: PowerShell parses it and
defines only the functions under test, which then run on files in a temporary folder.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "reset_db.ps1"
_SHELL = shutil.which("pwsh") or shutil.which("powershell")
_DEFINE = """
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null, [ref]$null)
foreach ($name in @('Resolve-DbPath', 'Copy-DbWithSidecars', 'Resolve-DocumentsDir', 'Clear-DocumentFiles')) {{
    $found = $ast.FindAll({{
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }}, $true) | Select-Object -First 1
    if (-not $found) {{ throw "missing function $name" }}
    . ([scriptblock]::Create($found.Extent.Text))
}}
"""

needs_powershell = pytest.mark.skipif(_SHELL is None, reason="PowerShell is not installed")


def _powershell(body: str, cwd: Path, env: dict[str, str]) -> str:
    """Define the functions under test, run *body* and return its output."""
    assert _SHELL is not None
    script = _DEFINE.format(script=str(_SCRIPT).replace("'", "''")) + body
    completed = subprocess.run(  # noqa: S603 — a found PowerShell and a literal script
        [_SHELL, "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return completed.stdout.strip()


def _environment(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "BRAIN_DB_PATH"}
    env.update(extra)
    return env


def _clear(documents: Path, root: Path) -> str:
    """The call that clears *documents*, with ``<root>/data`` as the project's data folder."""
    return (
        f"$r = Clear-DocumentFiles -DocumentsDir '{documents}' -DataRoot '{root / 'data'}'; "
        'Write-Output "RESULT=$r"'
    )


@needs_powershell
def test_the_database_comes_from_the_environment_first(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("BRAIN_DB_PATH=data/from-env-file.db\n", encoding="utf-8")

    resolved = _powershell(
        "Resolve-DbPath -EnvFilePath '.env'",
        tmp_path,
        _environment(BRAIN_DB_PATH="data/scratch.db"),
    )

    assert Path(resolved) == (tmp_path / "data" / "scratch.db").resolve()


@needs_powershell
def test_the_database_comes_from_the_env_file_without_quotes(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text('BRAIN_DB_PATH="data/from-env-file.db"\n', encoding="utf-8")

    resolved = _powershell("Resolve-DbPath -EnvFilePath '.env'", tmp_path, _environment())

    assert Path(resolved) == (tmp_path / "data" / "from-env-file.db").resolve()


@needs_powershell
def test_the_database_defaults_to_the_usual_file(tmp_path: Path) -> None:
    resolved = _powershell("Resolve-DbPath -EnvFilePath '.env'", tmp_path, _environment())

    assert Path(resolved) == (tmp_path / "data" / "omnibot.db").resolve()


@needs_powershell
def test_the_backup_holds_the_write_ahead_log_and_the_shared_memory(tmp_path: Path) -> None:
    database = tmp_path / "scratch.db"
    database.write_bytes(b"main")
    Path(f"{database}-wal").write_bytes(b"wal")
    Path(f"{database}-shm").write_bytes(b"shm")
    backup = tmp_path / "backups" / "scratch_pre-reset.db"
    backup.parent.mkdir()

    _powershell(
        f"Copy-DbWithSidecars -DbPath '{database}' -BackupPath '{backup}'",
        tmp_path,
        _environment(),
    )

    assert backup.read_bytes() == b"main"
    assert Path(f"{backup}-wal").read_bytes() == b"wal"
    assert Path(f"{backup}-shm").read_bytes() == b"shm"
    assert database.exists()


@needs_powershell
def test_a_backup_without_sidecars_copies_the_main_file_only(tmp_path: Path) -> None:
    database = tmp_path / "scratch.db"
    database.write_bytes(b"main")
    backup = tmp_path / "scratch_pre-reset.db"

    _powershell(
        f"Copy-DbWithSidecars -DbPath '{database}' -BackupPath '{backup}'",
        tmp_path,
        _environment(),
    )

    assert backup.read_bytes() == b"main"
    assert not Path(f"{backup}-wal").exists()
    assert not Path(f"{backup}-shm").exists()


@needs_powershell
def test_the_documents_folder_comes_from_the_environment_then_the_env_file_then_the_default(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text('DOCUMENTS_DIR="docs/from-env-file"\n', encoding="utf-8")

    from_file = _powershell("Resolve-DocumentsDir -EnvFilePath '.env'", tmp_path, _environment())
    from_env = _powershell(
        "Resolve-DocumentsDir -EnvFilePath '.env'",
        tmp_path,
        _environment(DOCUMENTS_DIR="docs/scratch"),
    )
    default = _powershell(
        "Resolve-DocumentsDir -EnvFilePath 'nothing.env'", tmp_path, _environment()
    )

    assert Path(from_file) == (tmp_path / "docs" / "from-env-file").resolve()
    assert Path(from_env) == (tmp_path / "docs" / "scratch").resolve()
    assert Path(default) == (tmp_path / "data" / "documents").resolve()


@needs_powershell
def test_a_reset_clears_the_kept_originals_and_the_queue_and_leaves_the_inbox(
    tmp_path: Path,
) -> None:
    documents = tmp_path / "data" / "documents"
    for name in ("originals", "queue/7", "inbox/normal"):
        (documents / name).mkdir(parents=True)
    (documents / "originals" / "a.txt").write_bytes(b"original canario")
    (documents / "queue" / "7" / "original.txt").write_bytes(b"cola canaria")
    (documents / "inbox" / "normal" / "nuevo.txt").write_bytes(b"bandeja canaria")

    result = _powershell(_clear(documents, tmp_path), tmp_path, _environment())

    assert result == "RESULT=True"
    assert not (documents / "originals").exists()
    assert not (documents / "queue").exists()
    assert (documents / "inbox" / "normal" / "nuevo.txt").read_bytes() == b"bandeja canaria"


@needs_powershell
def test_clearing_a_folder_that_does_not_exist_is_a_no_op(tmp_path: Path) -> None:
    result = _powershell(_clear(tmp_path / "data" / "absent", tmp_path), tmp_path, _environment())

    assert result == "RESULT=True"
    assert not (tmp_path / "data" / "absent").exists()


@needs_powershell
def test_a_junction_in_place_of_originals_is_removed_and_never_followed(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("a junction is a Windows reparse point")
    documents = tmp_path / "data" / "documents"
    documents.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ajeno.txt").write_bytes(b"no se toca")
    made = subprocess.run(  # noqa: S603 - fixed arguments, canary paths of a temporary folder
        ["cmd", "/c", "mklink", "/J", str(documents / "originals"), str(outside)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip("this system does not let the test create a junction")

    _powershell(_clear(documents, tmp_path), tmp_path, _environment())

    assert not (documents / "originals").exists()
    assert (outside / "ajeno.txt").read_bytes() == b"no se toca"


@needs_powershell
def test_the_backup_copies_the_database_files_and_never_the_documents(tmp_path: Path) -> None:
    """O8: ``originals/`` and ``queue/`` hold medical files and are not part of the backup."""
    data = tmp_path / "data"
    (data / "documents" / "originals").mkdir(parents=True)
    (data / "documents" / "originals" / "a.txt").write_bytes(b"original canario")
    database = data / "scratch.db"
    database.write_bytes(b"main")
    backup = tmp_path / "backups" / "scratch_pre-reset.db"
    backup.parent.mkdir()

    _powershell(
        f"Copy-DbWithSidecars -DbPath '{database}' -BackupPath '{backup}'",
        tmp_path,
        _environment(),
    )

    assert [entry.name for entry in backup.parent.iterdir()] == [backup.name]


def _planted_documents(folder: Path) -> Path:
    """A documents folder holding a kept original and a queued file, to see them survive."""
    (folder / "originals").mkdir(parents=True)
    (folder / "queue" / "7").mkdir(parents=True)
    (folder / "originals" / "a.txt").write_bytes(b"original canario")
    (folder / "queue" / "7" / "original.txt").write_bytes(b"cola canaria")
    return folder


@needs_powershell
@pytest.mark.parametrize(
    "where",
    ["outside", "data-other", "data/../outside"],
    ids=["outside data", "a sibling that starts with data", "a dotdot that leaves data"],
)
def test_the_documents_are_not_deleted_when_the_folder_is_not_inside_the_data_folder(
    tmp_path: Path, where: str
) -> None:
    (tmp_path / "data").mkdir()
    documents = _planted_documents(tmp_path / where)

    output = _powershell(_clear(tmp_path / where, tmp_path), tmp_path, _environment())

    assert "RESULT=False" in output
    assert "data" in output.split("RESULT=")[0]  # a clear message comes before the result
    assert (documents / "originals" / "a.txt").read_bytes() == b"original canario"
    assert (documents / "queue" / "7" / "original.txt").read_bytes() == b"cola canaria"


@needs_powershell
def test_the_data_folder_itself_is_not_a_documents_folder_to_clear(tmp_path: Path) -> None:
    documents = _planted_documents(tmp_path / "data")

    output = _powershell(_clear(tmp_path / "data", tmp_path), tmp_path, _environment())

    assert "RESULT=False" in output
    assert (documents / "originals" / "a.txt").exists()
