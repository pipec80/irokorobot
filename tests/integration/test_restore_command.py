"""`iroko-admin restore`, and what stays away while a restore is under way (Plan 0097).

The real command, the real server lifespan and real second processes; only restic is a stand-in.
Canaries only.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import timedelta
import hashlib
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.backup import job, restore as engine, restore_moves, run
from server.backup.lock import backup_lock, lock_file
from server.backup.snapshot import staging_folder
from server.exceptions import BrainMemoryError
from server.idle_gate import IdleGate
from server.main import app, lifespan
from server.memory.deletion_register import Deletion, DeletionKind
from server.settings import settings
from server.timestamps import instant_text

from scripts.harness_process import child_environment
from server import admin_cli, db, main
from tests.support.restore_home import (
    CANARY,
    DOCUMENT,
    LATER,
    NOW,
    Household,
    back_up,
    data_tree,
    database_bytes,
    forget_for_good,
    opened_household,
    restore,
    restoring,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.integration

_HALF_WAY = "La restauración quedó a medias"
_ENROL = "Vuelve a enrolar tu cara y tu voz."
_IN_COURSE = (
    "Hay un respaldo o una restauración en curso: espera a que termine y vuelve a arrancar."
)

# Opens the live database as the server or a tool does, then holds it until it is killed or its
# standard input closes.
_OPENER = """
import sqlite3, sys
database, state = sys.argv[1], sys.argv[2]
connection = sqlite3.connect(database, isolation_level=None)
connection.execute("PRAGMA journal_mode = WAL")
connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
if state == "reading":
    connection.execute("BEGIN")
    connection.execute("SELECT * FROM meta").fetchall()
if state == "wrote":
    connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('zz_canary', 'x')")
print("open", flush=True)
sys.stdin.readline()
"""

_HOLDER = """
import asyncio, sys
from server.backup.lock import backup_lock

async def main():
    async with backup_lock():
        print("held", flush=True)
        await asyncio.to_thread(sys.stdin.readline)

asyncio.run(main())
"""


@pytest.fixture
async def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Household]:
    """A home that was backed up, lost a fact since, and has the server stopped."""
    async with opened_household(tmp_path, monkeypatch) as seeded:
        monkeypatch.setattr(admin_cli, "_server_answers", lambda: False)
        await back_up()
        await forget_for_good(Deletion(DeletionKind.LITERAL_FACT, seeded.fact))
        await db.close_db()
        yield seeded


def _asked(answer: str, prompts: list[str]) -> Callable[[str], str]:
    def read(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    return read


async def _command(
    command: str = "restore",
    *,
    answer: str = "SI",
    actor: str = "canario",
    snapshot: str | None = None,
    list_only: bool = False,
    lines: list[str] | None = None,
    prompts: list[str] | None = None,
) -> tuple[int, str]:
    """Run the command; return its code and what it said, without the database's line."""
    said: list[str] = [] if lines is None else lines
    code = await run_admin_command(
        AdminRequest(command=command, actor_label=actor, snapshot=snapshot, list_only=list_only),
        read_text=_asked(answer, [] if prompts is None else prompts),
        read_secret=_asked("", []),
        write_text=said.append,
        now=instant_text(LATER),
    )
    return code, "\n".join(line for line in said if not line.startswith("Base de datos:"))


def _no_paths(said: str) -> None:
    assert str(settings.brain_db_path.parent) not in said
    assert str(settings.documents_dir) not in said
    assert "zz-canary" not in said


# --- the question ---------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["si", "Si", "SI ", "", "no", "yes"])
async def test_only_the_exact_SI_restores(  # noqa: N802 - the word the owner types
    household: Household, answer: str
) -> None:
    before = data_tree()

    code, said = await _command(answer=answer)

    assert code == 1
    assert "Operación cancelada." in said
    assert data_tree() == before
    assert not restoring().exists()


async def test_the_question_says_the_date_and_the_counts(household: Household) -> None:
    lines: list[str] = []
    seen: list[str] = []

    def read(prompt: str) -> str:
        seen.extend(lines)
        assert prompt == "Escribe SI para confirmar: "
        return "no"

    await run_admin_command(
        AdminRequest(command="restore", actor_label="canario"),
        read_text=read,
        read_secret=read,
        write_text=lines.append,
        now=instant_text(NOW + timedelta(days=2)),
    )

    said = "\n".join(seen)
    assert "hace 2 días" in said
    assert "documentos guardados: 1" in said
    assert "en espera de lectura: 1" in said
    assert "borrados hechos después, que se volverán a aplicar: 1" in said


async def test_a_restore_says_what_stays_and_what_to_do(household: Household) -> None:
    code, said = await _command()

    assert code == 0
    assert _ENROL in said
    assert "just onboard" in said
    assert "just speaker-auth-demo --enroll" in said
    [aside] = (settings.brain_db_path.parent / "backups").glob("before-restore-*")
    assert f"backups/{aside.name}" in said
    assert "lo que habías borrado" in said
    assert "las caras y voces" in said
    _no_paths(said)
    assert f"{CANARY}-dato".encode() not in database_bytes()
    assert not restoring().exists()


async def test_with_no_register_here_it_warns_that_later_deletions_return(
    household: Household,
) -> None:
    (settings.brain_db_path.parent / "deletions.jsonl").unlink()

    code, said = await _command()

    assert code == 0
    assert "si borraste algo después de ese respaldo, volverá" in said


async def test_documents_on_another_volume_are_named_apart(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restore_moves, "_same_volume", lambda *_: False)

    code, said = await _command()

    assert code == 0
    assert "en tu carpeta de documentos" in said
    _no_paths(said)


# --- the server -----------------------------------------------------------------------------------


async def test_it_refuses_while_the_server_answers(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The server was started while the question was on the screen.
    monkeypatch.setattr(admin_cli, "_server_answers", lambda: True)
    before = data_tree()

    code, said = await _command()

    assert code == 1
    assert "El servidor está encendido" in said
    assert data_tree() == before


@asynccontextmanager
async def _other_process(script: str, ready: bytes, *args: str) -> AsyncIterator[None]:
    """A real second process, holding what ``script`` takes until it is killed."""
    other = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        *args,
        cwd=settings.brain_db_path.parent.parent,
        env=child_environment() | {"BRAIN_DB_PATH": str(settings.brain_db_path)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert other.stdout is not None
        async with asyncio.timeout(60):
            assert (await other.stdout.readline()).strip() == ready
        yield
    finally:
        other.kill()
        await other.wait()


def _database_files() -> dict[str, bytes]:
    """The live database and its log; the wal-index belongs to whoever has it open."""
    database = settings.brain_db_path
    found = (database, database.with_name(database.name + "-wal"))
    return {path.name: path.read_bytes() for path in found if path.exists()}


@pytest.mark.process
@pytest.mark.parametrize("state", ["idle", "reading", "wrote"])
async def test_it_refuses_while_another_process_has_the_database_open(
    household: Household, state: str
) -> None:
    async with _other_process(_OPENER, b"open", str(settings.brain_db_path), state):
        before = _database_files()

        code, said = await _command()

        assert code == 1
        assert "La base de datos está en uso" in said
        assert _database_files() == before
        assert not restore_moves.pending()
        assert list((settings.brain_db_path.parent / "backups").glob("before-restore-*")) == []
    _no_paths(said)

    # Once it is gone, the same command goes through.
    assert (await _command())[0] == 0


@pytest.mark.process
async def test_the_log_a_killed_process_left_is_not_rewritten_by_a_failed_restore(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _other_process(_OPENER, b"open", str(settings.brain_db_path), "wrote"):
        pass  # killed with its write still in the log
    before = _database_files()
    assert len(before) == 2
    monkeypatch.setattr(db, "run_migrations", _fail)

    code, said = await _command()

    assert code == 1
    assert "No se restauró nada" in said
    assert _database_files() == before


async def _fail() -> None:
    raise BrainMemoryError("zz-canary")


# --- what goes wrong ------------------------------------------------------------------------------


async def test_a_failure_says_that_nothing_was_restored(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "run_migrations", _fail)
    before = data_tree()

    code, said = await _command()

    assert code == 1
    assert "No se restauró nada (failed)." in said
    assert "Tus datos quedaron como estaban." in said
    assert _HALF_WAY not in said
    assert _ENROL not in said
    assert data_tree() == before
    _no_paths(said)


async def test_a_wrong_password_is_said_in_plain_words(household: Household) -> None:
    household.home.fake.script(exits={"restore": 12}, says="zz-canary-restic-output")

    code, said = await _command()

    assert code == 1
    assert "(wrong_password)" in said
    _no_paths(said)


async def test_an_undo_that_cannot_finish_says_half_way_and_the_next_run_finishes(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = data_tree()

    def refuse(path: Path) -> None:
        raise PermissionError("zz-canary-held-open")

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_migrations", _fail)
        patch.setattr(restore_moves, "_remove", refuse)
        code, said = await _command()

    assert code == 1
    assert _HALF_WAY in said
    assert "just restore" in said
    assert "Tus datos quedaron como estaban." not in said
    assert restore_moves.pending()

    # `just restore`, with no name: it finishes the undo and goes no further.
    code, said = await _command(actor="")

    assert code == 1
    assert "se deshizo" in said
    assert "--actor" in said
    assert data_tree() == before


async def test_a_half_way_restore_that_cannot_be_finished_says_where_the_data_is(
    household: Household,
) -> None:
    restore_moves.progress_path().write_bytes(b"{")

    code, said = await _command()

    assert code == 1
    assert "backups/before-restore-" in said
    assert "No borres" in said
    assert "pide ayuda" in said
    assert _HALF_WAY not in said
    assert "No se restauró nada" not in said
    assert restore_moves.pending()
    _no_paths(said)


@pytest.mark.parametrize("command", ["health", "backup", "list", "status", "audit"])
@pytest.mark.parametrize("database", ["present", "moved away"])
async def test_no_other_command_runs_while_a_restore_is_half_way(
    household: Household, command: str, database: str
) -> None:
    restore_moves.progress_path().write_bytes(b"{}")
    if database == "moved away":
        settings.brain_db_path.unlink()
    before = data_tree()

    code, said = await _command(command)

    assert code == 1
    assert said == engine.RESTORE_PENDING
    assert data_tree() == before


async def test_while_a_backup_runs_it_is_refused(household: Household) -> None:
    before = data_tree()

    async with backup_lock():
        code, said = await _command()

    assert code == 1
    assert "Hay otro respaldo o una restauración en curso" in said
    assert _HALF_WAY not in said
    assert data_tree() == before


async def test_a_bad_actor_label_is_said_before_anything_is_fetched(household: Household) -> None:
    before = data_tree()

    code, said = await _command(actor="x" * 81)

    assert code == 1
    assert "actor label" in said
    assert "restore" not in household.home.fake.commands()
    assert data_tree() == before


async def test_a_ctrl_c_at_the_question_moves_nothing(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = data_tree()
    lines: list[str] = []
    moved: list[object] = []
    monkeypatch.setattr(restore_moves, "move_aside", lambda *args: moved.append(args))

    def interrupted(prompt: str) -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()  # what asyncio's handler does at the first Ctrl+C
        return "SI"

    async def command() -> None:
        await run_admin_command(
            AdminRequest(command="restore", actor_label="canario"),
            read_text=interrupted,
            read_secret=interrupted,
            write_text=lines.append,
            now=instant_text(LATER),
        )

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(command())

    assert moved == []
    assert data_tree() == before
    assert any("Restauración interrumpida" in line for line in lines)


# --- the list --------------------------------------------------------------------------------------


async def test_the_list_shows_date_and_id_newest_first_and_changes_nothing(
    household: Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "household_timezone", "America/Santiago")
    await back_up()
    await db.close_db()
    before = data_tree()

    code, said = await _command(list_only=True, actor="")

    assert code == 0
    first, second = said.splitlines()
    # The stand-in's snapshots are one minute apart, at -03:00.
    assert first.startswith("2026-12-24 10:")
    assert second.startswith("2026-12-24 10:")
    assert first > second
    assert [len(line.split()[-1]) for line in (first, second)] == [8, 8]
    assert data_tree() == before


async def test_the_list_says_when_there_is_none(household: Household) -> None:
    shutil.rmtree(household.home.repository)
    household.home.plug_in_repository()

    code, said = await _command(list_only=True, actor="")

    assert code == 0
    assert said == "No hay respaldos en el disco de respaldo."


async def test_a_list_that_cannot_be_read_says_why(household: Household) -> None:
    shutil.rmtree(household.home.repository)

    code, said = await _command(list_only=True, actor="")

    assert code == 1
    assert "(repository_missing)" in said
    _no_paths(said)


def test_the_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    def parsed(*args: str) -> AdminRequest:
        return admin_cli._request(admin_cli._parser().parse_args(["restore", *args]))

    assert parsed() == AdminRequest(command="restore", actor_label="")
    request = parsed("--snapshot", "0123abcd", "--actor", "Canary", "Owner")
    assert (request.snapshot, request.actor_label) == ("0123abcd", "Canary Owner")
    assert parsed("--list").list_only
    with pytest.raises(SystemExit):
        parsed("--list", "--snapshot", "0123abcd")


# --- what else goes back in time ------------------------------------------------------------------

_GOES_BACK = "Lo que archivaste, corregiste o revocaste después de ese respaldo, y tu PIN, "


async def test_the_owner_is_told_what_else_goes_back_before_the_question(
    household: Household,
) -> None:
    lines: list[str] = []
    seen: list[str] = []

    def read(_prompt: str) -> str:
        seen.extend(lines)
        return "SI"

    code = await run_admin_command(
        AdminRequest(command="restore", actor_label="canario"),
        read_text=read,
        read_secret=read,
        write_text=lines.append,
        now=instant_text(LATER),
    )

    assert code == 0
    assert _GOES_BACK + "vuelven a como estaban ese día." in seen
    after = "\n".join(lines[len(seen) :])
    assert _GOES_BACK + "volvieron a como estaban ese día." in after
    assert "Revísalos; si habías cambiado el PIN, cámbialo de nuevo." in after


@pytest.mark.parametrize("approved", [True, False])
async def test_the_approvals_to_give_again_are_counted(
    household: Household, approved: bool
) -> None:
    if approved:
        await db.open_db()
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE document_jobs SET state = 'approved', title = 'Nota', level = 'normal'"
            )
        await back_up()
        await db.close_db()

    code, said = await _command()

    assert code == 0
    line = "Documentos que habías aprobado y vuelven a esperar tu aprobación: 1."
    assert (line in said) is approved
    assert ("`just admin docs pending`" in said) is approved
    assert ("`just admin docs review <número>`" in said) is approved
    if approved:
        assert said.index("docs pending") < said.index("docs review")


_UNRECORDED = {
    1: ("1 archivo del respaldo no tenía registro y no se restauró: sigue dentro de ese respaldo."),
    2: (
        "2 archivos del respaldo no tenían registro y no se restauraron: siguen dentro de ese "
        "respaldo."
    ),
}


@pytest.mark.parametrize("files", [0, 1, 2])
async def test_the_files_with_no_row_are_counted_and_never_named(
    household: Household, monkeypatch: pytest.MonkeyPatch, files: int
) -> None:
    documents = settings.documents_dir
    content = b"zz-canary-stored-during-the-backup"
    sha256 = hashlib.sha256(content).hexdigest()
    late = [documents / "originals" / f"{sha256}.md", documents / "queue" / ".staging-0f0f.md"]
    save = run.restic.save

    async def write_then_save(*args: object, **kwargs: object) -> object:
        for path in late[:files]:
            path.write_bytes(content)
        return await save(*args, **kwargs)  # type: ignore[arg-type]  # passed through untouched

    with monkeypatch.context() as patch:
        patch.setattr(run.restic, "save", write_then_save)
        await back_up()
    await db.close_db()
    for path in late[:files]:
        path.unlink()  # a lost disk: only the backup has it now

    code, said = await _command()

    assert code == 0
    assert [line for line in _UNRECORDED.values() if line in said] == (
        [_UNRECORDED[files]] if files else []
    )
    assert ("no se restaur" in said) is bool(files)
    assert sha256 not in said
    assert "staging" not in said


_TO_REVIEW = "La base restaurada tiene detalles por revisar: mira `just db-health`."


@pytest.mark.parametrize("untidy", [True, False])
async def test_a_base_with_details_is_restored_and_says_so(
    household: Household, untidy: bool
) -> None:
    if untidy:
        with closing(sqlite3.connect(settings.brain_db_path, isolation_level=None)) as off:
            off.execute("UPDATE entities SET created_at = '2026-01-01'")
        await back_up()
        await db.close_db()

    code, said = await _command()

    assert code == 0
    assert "Restauración terminada." in said
    assert (_TO_REVIEW in said) is untidy
    assert "entities" not in said


@pytest.mark.parametrize("references, times", [(3, "3 veces"), (5, "5 veces"), (1, "1 vez")])
async def test_the_voice_is_asked_as_many_times_as_the_server_needs(
    household: Household, monkeypatch: pytest.MonkeyPatch, references: int, times: str
) -> None:
    monkeypatch.setattr(settings, "speaker_min_reference_count", references)

    code, said = await _command()

    assert code == 0
    assert f"`just speaker-auth-demo --enroll` {times} (voz)." in said


async def test_a_damaged_register_here_asks_for_help(household: Household) -> None:
    (settings.brain_db_path.parent / "deletions.jsonl").write_bytes(b"zz-canary-damaged\n")

    code, said = await _command()

    assert code == 1
    assert "(register_conflict)" in said
    assert "pide ayuda" in said
    assert "hace volver lo que borraste" in said
    _no_paths(said)


def test_the_recipe_fails_when_the_restore_fails() -> None:
    justfile = (Path(__file__).parents[2] / "justfile").read_text(encoding="utf-8")
    recipe = justfile.split("\nrestore *ARGS:\n", 1)[1].split("\n\n", 1)[0]

    assert not [line for line in recipe.splitlines() if line.lstrip().startswith("-")]


def _leave_half_way() -> None:
    """What a restore leaves when it is cut before its first move."""
    plan = restore_moves.plan_moves("before-restore-20261224-100000", new_register=False)
    restore_moves._write(restore_moves._Phase.MOVING, plan)


# --- the server's start ---------------------------------------------------------------------------


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real lifespan over the temporary home, with no model."""
    for switch in (
        "face_authentication_enabled",
        "speaker_authentication_enabled",
        "document_queue_enabled",
    ):
        monkeypatch.setattr(settings, switch, False)
    monkeypatch.setattr(settings, "memory_enabled", True)
    monkeypatch.setattr(main.stt, "preload", lambda: None)
    monkeypatch.setattr(main.tts, "preload", lambda: None)
    monkeypatch.setattr(main, "remove_leftover_staging", run.remove_leftover_staging)
    monkeypatch.setattr(main, "start_refusal", engine.start_refusal)
    gate = IdleGate(timedelta(seconds=120))
    monkeypatch.setattr(job, "idle_gate", gate)
    monkeypatch.setattr(job, "utc_now", lambda: LATER)


async def _refused_start() -> str:
    with pytest.raises(RuntimeError) as stopped:
        async with lifespan(app):
            pytest.fail("the server started")
    assert not db.is_open()
    return str(stopped.value)


@pytest.mark.parametrize("backups", [True, False])
async def test_the_server_does_not_start_while_a_restore_is_half_way(
    household: Household, server: None, monkeypatch: pytest.MonkeyPatch, backups: bool
) -> None:
    monkeypatch.setattr(settings, "backup_enabled", backups)
    _leave_half_way()
    aside = settings.brain_db_path.parent / "backups" / "before-restore-20261224-100000"
    aside.mkdir(parents=True, exist_ok=True)
    settings.brain_db_path.replace(aside / settings.brain_db_path.name)  # as the cut one did
    staging_folder().mkdir(parents=True)
    before = data_tree()

    said = await _refused_start()

    assert said == "Hay una restauración a medias: ejecuta `just restore`."
    assert not settings.brain_db_path.exists()
    assert data_tree() == before  # not even the start-up cleanup ran


@pytest.mark.parametrize("backups", [True, False])
async def test_the_server_does_not_start_while_the_lock_is_held(
    household: Household, server: None, monkeypatch: pytest.MonkeyPatch, backups: bool
) -> None:
    monkeypatch.setattr(settings, "backup_enabled", backups)
    before = data_tree()

    async with backup_lock():
        said = await _refused_start()

    assert said == _IN_COURSE
    assert data_tree() == before


@pytest.mark.process
async def test_the_server_does_not_start_while_another_process_holds_the_lock(
    household: Household, server: None
) -> None:
    async with _other_process(_HOLDER, b"held"):
        said = await _refused_start()

    assert said == _IN_COURSE


async def test_looking_at_the_lock_makes_no_file(household: Household, server: None) -> None:
    lock_file().unlink()

    async with lifespan(app):
        assert app.state.ready is True

    assert not lock_file().exists()


async def test_the_server_starts_after_a_restore_with_no_backup_before_a_migration(
    household: Household, server: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await restore()
    monkeypatch.setattr(settings, "backup_enabled", True)
    job.idle_gate.request_started()  # the daily job waits: only a migration's backup could run
    calls = len(household.home.fake.calls())

    async with lifespan(app):
        assert app.state.ready is True

    assert len(household.home.fake.calls()) == calls
    assert household.original.read_bytes() == DOCUMENT
