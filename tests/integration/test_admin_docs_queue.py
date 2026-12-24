"""`iroko-admin docs queue | pending | review | cancel` (Plan 0093 Task 7): the owner's side of the queue.

Through ``run_admin_command`` with the server up: no PIN for the two listings, the PIN first for a
review, a cancel and ``queue --now``, then what the job holds and ``SI``; an approval is a decision
the running server stores later (Task 8). Every threat of ``threat-model-task7.md`` has its test,
named in the Task 7 report. Canary names, texts and an invented PIN only; hostile strings are
built from escape characters, never from a real file.
"""

from __future__ import annotations

from itertools import count
import logging
import sqlite3
from typing import TYPE_CHECKING

import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.cognition.pin_credentials import hash_pin
from server.memory import document_jobs, document_store
from server.memory.admin_audit import list_admin_operations
from server.memory.declarative import upsert_entity
from server.memory.document_jobs import JobState, Lane, NewJob
from server.memory.document_report import (
    HOLDS_A_CODE,
    NearDuplicate,
    near_duplicate_line,
)
from server.memory.household_authorization import bootstrap_initial_owner
from server.memory.owner_credentials import save_owner_pin_credential
from server.settings import settings

from server import admin_cli, db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = "2026-12-09T12:00:00.000000+00:00"
_PIN = "482173"
_NAME = "informe canario.pdf"
_TITLE = "Informe canario"
_SUGGESTED = "informe canario"  # what the file name suggests: the name, as it is
_COPY_NAMES = (
    "informe canario (1).pdf",
    "informe canario - copia.pdf",
    "Copia de informe canario.pdf",
)
_VOCABULARY = [
    "alfa",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "eta",
    "theta",
    "iota",
    "kappa",
    "lambda",
    "sigma",
    "omicron",
    "tau",
    "upsilon",
    "phi",
    "chi",
    "psi",
    "omega",
    "nu",
    "xi",
    "rho",
    "pi",
    "mu",
    "canario",
    "hilo",
    "cobre",
    "sauce",
    "roble",
    "pino",
    "nube",
    "lago",
    "cima",
    "valle",
    "isla",
    "duna",
    "bahia",
    "cabo",
    "faro",
    "muelle",
    "puente",
    "torre",
    "arco",
    "domo",
    "patio",
    "jardin",
    "huerto",
    "prado",
    "monte",
]
_SHAS = count(1)
_ESC = chr(27)
_BEL = chr(7)
_RLO = chr(0x202E)


def _prose(seed: int, sentences: int = 40) -> str:
    """Invented prose of ``sentences`` sentences of six words, fixed by ``seed``."""
    words = _VOCABULARY
    return " ".join(
        "El "
        + " ".join(words[(seed * 31 + n * 17 + k * 5) % len(words)] for k in range(6))
        + f" informe{n}."
        for n in range(sentences)
    )


def _chunks(text: str, size: int = 1000) -> list[str]:
    """The text cut into pieces of at most ``size`` characters, on word boundaries."""
    pieces: list[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > size:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    return [*pieces, current] if current else pieces


class _Script:
    """A scripted reader: returns queued answers in order and records the prompts.

    ``on_confirm`` runs when the confirmation prompt arrives: a test uses it to change the world
    between what the owner was shown and what the owner confirms (a race, a lock).
    """

    def __init__(self, *answers: str, on_confirm: Callable[[], object] | None = None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.on_confirm = on_confirm

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.on_confirm is not None and prompt.startswith("Escribe SI"):
            self.on_confirm()
        return self.answers.pop(0)


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """An owner with a PIN; the database closed (the command opens it, as the CLI does)."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "data" / "queue.db")
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "documents")
    (tmp_path / "data").mkdir()
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    person = await upsert_entity(name="Canario", type="person")
    await bootstrap_initial_owner(person_entity_id=person, confirmed_person_entity_id=person)
    await save_owner_pin_credential(person_entity_id=person, credential=hash_pin(_PIN))
    await db.close_db()
    db._conn = None
    yield person
    if db._conn is not None:
        await db.close_db()
        db._conn = None


def _request(
    action: str,
    row_id: int | None = None,
    *,
    dry_run: bool = False,
    now_job: int | None = None,
    all_jobs: bool = False,
    rereads: bool = False,
) -> AdminRequest:
    return AdminRequest(
        command="docs",
        action=action,
        row_id=row_id,
        dry_run=dry_run,
        now_job=now_job,
        all_jobs=all_jobs,
        rereads=rereads,
    )


async def _run(
    request: AdminRequest, *answers: str, pin: str = _PIN, script: _Script | None = None
) -> tuple[int, list[str]]:
    lines: list[str] = []
    reader = script or _Script(*answers)
    code = await run_admin_command(
        request,
        read_text=reader,
        read_secret=_Script(pin, pin, pin),
        write_text=lines.append,
        now=_NOW,
    )
    return code, lines


def _sql(statement: str, *values: object) -> list[tuple[object, ...]]:
    """One statement on a second connection to the database file (a race, a look inside)."""
    connection = sqlite3.connect(settings.brain_db_path, isolation_level=None)
    try:
        return connection.execute(statement, values).fetchall()
    finally:
        connection.close()


async def _seed_job(
    name: str = _NAME,
    pages: tuple[str, ...] | None = None,
    *,
    fmt: document_jobs.DocumentFileFormat = "pdf",
    replaces: int | None = None,
    lane: Lane = Lane.LIGHT,
    state: JobState = JobState.READ,
    level: document_store.DocumentLevel = "normal",
) -> int:
    """A job moved to ``read`` (or left ``queued``) with its staged units."""
    texts = pages if pages is not None else (_prose(1),)
    await db.open_db()
    try:
        async with db.transaction() as conn:
            job_id = await document_jobs.insert_job(
                conn,
                NewJob(
                    file_sha256=f"{next(_SHAS):064x}",
                    file_name=name,
                    format=fmt,
                    lane=lane,
                    suggested_level=level,
                    units_total=len(texts),
                    replaces_source_id=replaces,
                ),
            )
        if state is JobState.QUEUED:
            return job_id
        claimed = await document_jobs.claim_next(frozenset({lane}))
        assert claimed is not None
        assert claimed.id == job_id
        for index, text in enumerate(texts):
            await document_jobs.stage_unit(job_id, index, text, 0.9)
        await document_jobs.advance(job_id, JobState.READ)
    finally:
        await db.close_db()
        db._conn = None
    return job_id


async def _stored(
    owner: int,
    title: str = _TITLE,
    text: str | None = None,
    level: document_store.DocumentLevel = "normal",
) -> int:
    """A stored source of the owner, with one section."""
    await db.open_db()
    try:
        async with db.transaction() as conn:
            return await document_store.insert_source(
                conn,
                source=document_store.NewSource(
                    owner_entity_id=owner,
                    title=title,
                    file_sha256=f"{next(_SHAS):064x}",
                    format="md",
                    level=level,
                    channel="admin_local",
                    loaded_at="2026-12-01T10:00:00.000000+00:00",
                    loaded_by_entity_id=owner,
                ),
                sections=[
                    document_store.NewSection(position=index, heading="", body=body)
                    for index, body in enumerate(_chunks(text if text is not None else _prose(1)))
                ],
            )
    finally:
        await db.close_db()
        db._conn = None


async def _person(name: str) -> int:
    """Another person of the household, for a source that is not the owner's."""
    await db.open_db()
    try:
        return await upsert_entity(name=name, type="person")
    finally:
        await db.close_db()
        db._conn = None


def _job_row(job_id: int) -> tuple[object, ...]:
    """state, title, level, document_date, replaces_source_id, refusal_reason, read_now."""
    rows = _sql(
        "SELECT state, title, level, document_date, replaces_source_id, refusal_reason, read_now "
        "FROM document_jobs WHERE id = ?",
        job_id,
    )
    assert len(rows) == 1
    return rows[0]


def _state(job_id: int) -> str:
    return str(_job_row(job_id)[0])


def _units(job_id: int) -> int:
    return int(str(_sql("SELECT COUNT(*) FROM document_job_units WHERE job_id = ?", job_id)[0][0]))


async def _audit() -> list[tuple[str, str, str | None, str, str | None]]:
    await db.open_db()
    try:
        rows = await list_admin_operations()
    finally:
        await db.close_db()
        db._conn = None
    return [
        (r.operation.value, r.target_kind.value, r.field_id, r.outcome.value, r.reason)
        for r in rows
    ]


def _shown(lines: list[str]) -> str:
    return "\n".join(lines)


# --- the listings: no PIN, counts only (T1) ------------------------------------------------------


async def test_the_queue_lists_ids_states_and_counts_without_the_pin_and_without_a_name(
    owner: int,
) -> None:
    """T1: the listing asks no PIN and prints no file name, title or text."""
    read = await _seed_job(_COPY_NAMES[0], (_prose(2), _prose(3)))
    queued = await _seed_job(state=JobState.QUEUED)
    secret = _Script()  # a PIN prompt would pop from an empty script and fail the test
    lines: list[str] = []

    code = await run_admin_command(
        _request("queue"),
        read_text=_Script(),
        read_secret=secret,
        write_text=lines.append,
        now=_NOW,
    )

    shown = _shown(lines)
    assert code == 0
    assert secret.prompts == []
    assert f"[{queued}] en espera" in shown
    assert f"[{read}] lista para revisar" in shown
    assert "2/2 unidades" in shown
    assert "formato pdf" in shown
    for forbidden in ("informe", "canario", "El alfa", "Copia"):
        assert forbidden not in shown.replace("Base de datos", "")


async def test_the_queue_estimates_the_time_left_of_a_job_being_read(owner: int) -> None:
    job_id = await _seed_job(
        pages=(_prose(1), _prose(2), _prose(3), _prose(4)), state=JobState.QUEUED
    )
    await db.open_db()
    try:
        await document_jobs.claim_next(frozenset({Lane.LIGHT}))
        await document_jobs.stage_unit(job_id, 0, _prose(1), 0.9)
    finally:
        await db.close_db()
        db._conn = None
    _sql(
        "UPDATE document_jobs SET created_at = ? WHERE id = ?",
        "2026-12-09T11:50:00.000000+00:00",  # ten minutes before _NOW
        job_id,
    )

    code, lines = await _run(_request("queue"))

    shown = _shown(lines)
    assert code == 0
    assert "1/4 unidades" in shown
    assert "transcurrido 10 min" in shown
    assert "faltan unos 30 min" in shown  # 10 min x 3 units left / 1 unit read
    assert "Estimación del carril ligero:" in shown  # the rule is printed, never hidden


async def _legacy_source(owner: int, title: str) -> int:
    """A source stored before Plan 0092 (no original was kept for it)."""
    await db.open_db()
    try:
        async with db.transaction() as conn:
            return await document_store.insert_source(
                conn,
                source=document_store.NewSource(
                    owner_entity_id=owner,
                    title=title,
                    file_sha256=f"{next(_SHAS):064x}",
                    format="md",
                    level="normal",
                    channel="admin_local",
                    loaded_at="2026-12-01T10:00:00.000000+00:00",
                    loaded_by_entity_id=owner,
                    pipeline_version=document_store.LEGACY_PIPELINE_VERSION,
                ),
                sections=[document_store.NewSection(position=0, heading="", body=_prose(2, 5))],
            )
    finally:
        await db.close_db()
        db._conn = None


async def test_the_queue_lists_the_sources_with_no_original_by_id_and_count_never_by_title(
    owner: int,
) -> None:
    first = await _legacy_source(owner, "Epicrisis secreta canaria")
    second = await _legacy_source(owner, "Receta secreta canaria")

    code, lines = await _run(_request("queue"))

    shown = _shown(lines)
    assert code == 0
    assert "Sin original: 2" in shown
    assert f"[{first}] sin original: vuelve a dejar el archivo" in shown
    assert f"[{second}] sin original: vuelve a dejar el archivo" in shown
    assert "secreta" not in shown


async def test_the_queue_says_nothing_of_originals_when_every_source_is_current(
    owner: int,
) -> None:
    await _stored(owner)

    _code, lines = await _run(_request("queue"))

    assert "sin original" not in _shown(lines).lower()


async def test_a_job_with_no_unit_read_yet_has_no_estimate(owner: int) -> None:
    await _seed_job(state=JobState.QUEUED)

    _code, lines = await _run(_request("queue"))

    assert "sin estimación" in _shown(lines)


async def test_the_queue_says_why_a_job_ended_lately_and_counts_the_files_nothing_reads(
    owner: int, tmp_path: Path
) -> None:
    job_id = await _seed_job(state=JobState.QUEUED)
    await db.open_db()
    try:
        await document_jobs.finish(job_id, JobState.REFUSED, reason=HOLDS_A_CODE)
    finally:
        await db.close_db()
        db._conn = None
    inbox = tmp_path / "documents" / "inbox" / "normal"
    inbox.mkdir(parents=True)
    (inbox / "informe canario.xyz").write_bytes(b"x")

    code, lines = await _run(_request("queue"))

    shown = _shown(lines)
    assert code == 0
    assert f"[{job_id}] rechazado: {HOLDS_A_CODE}" in shown
    assert "1 de un formato que no se admite" in shown
    assert "informe canario" not in shown


@pytest.mark.parametrize(
    "review_days, ended_days, listed",
    [(1, 14, True), (14, 1, False)],
    ids=["review window short, list window long", "review window long, list window short"],
)
async def test_the_ended_list_window_is_its_own_setting_not_the_review_expiry(
    owner: int,
    monkeypatch: pytest.MonkeyPatch,
    review_days: int,
    ended_days: int,
    listed: bool,
) -> None:
    """M10: the days a read job may wait and the days an ended job is listed are two settings."""
    monkeypatch.setattr(settings, "document_queue_review_days", review_days)
    monkeypatch.setattr(settings, "document_queue_ended_days", ended_days)
    job_id = await _seed_job(state=JobState.QUEUED)
    await db.open_db()
    try:
        await document_jobs.finish(job_id, JobState.REFUSED, reason=HOLDS_A_CODE)
    finally:
        await db.close_db()
        db._conn = None
    _sql(
        "UPDATE document_jobs SET updated_at = ? WHERE id = ?",
        "2026-12-06T12:00:00.000000+00:00",  # three days before _NOW
        job_id,
    )

    _code, lines = await _run(_request("queue"))

    assert (f"[{job_id}] rechazado: {HOLDS_A_CODE}" in _shown(lines)) is listed


async def test_an_empty_queue_says_so(owner: int) -> None:
    code, lines = await _run(_request("queue"))

    assert code == 0
    assert "No hay documentos en la cola." in lines


async def test_pending_lists_the_read_jobs_by_id_and_marks_a_re_read(owner: int) -> None:
    """T1: counts only, no PIN."""
    source = await _stored(owner)
    first = await _seed_job()
    again = await _seed_job(_COPY_NAMES[1], replaces=source)
    await _seed_job(state=JobState.QUEUED)
    secret = _Script()
    lines: list[str] = []

    code = await run_admin_command(
        _request("pending"),
        read_text=_Script(),
        read_secret=secret,
        write_text=lines.append,
        now=_NOW,
    )

    shown = _shown(lines)
    assert code == 0
    assert secret.prompts == []
    assert f"[{first}] formato pdf, 1 unidades" in shown
    assert f"[{again}]" in shown
    assert f"re-lectura de [{source}]" in shown
    assert shown.count("formato pdf") == 2  # the queued one is not pending
    for forbidden in ("informe", "canario", "El alfa"):
        assert forbidden not in shown.replace("Base de datos", "")


async def test_pending_with_nothing_to_review_says_so(owner: int) -> None:
    code, lines = await _run(_request("pending"))

    assert code == 0
    assert "No hay trabajos esperando revisión." in lines


# --- a review: the PIN first, the report, the answers, SI (T2, T7, T8, T9) -----------------------


async def test_a_review_with_a_wrong_pin_shows_nothing_and_approves_nothing(owner: int) -> None:
    """T7: a failed PIN prints no preview, changes no row and is audited as refused."""
    job_id = await _seed_job()

    code, lines = await _run(_request("review", job_id), "", "", "", "SI", pin="000000")

    shown = _shown(lines)
    assert code == 1
    assert "Sin verificación de la persona titular" in shown
    assert "El alfa" not in shown
    assert "Primeras líneas" not in shown
    assert _state(job_id) == "read"
    assert await _audit() == [("add", "document", f"job:{job_id}", "refused", "pin")]


async def test_a_review_shows_the_report_and_the_preview_and_approves_what_the_owner_accepts(
    owner: int,
) -> None:
    job_id = await _seed_job()
    script = _Script("", "", "", "SI")

    code, lines = await _run(_request("review", job_id), script=script)

    shown = _shown(lines)
    assert code == 0
    assert "Primeras líneas" in shown
    assert "El alfa" in shown  # the owner sees the text, after the PIN
    assert near_duplicate_line(None) in lines
    state, title, level, day, replaces, _reason, _now = _job_row(job_id)
    assert (state, title, level, replaces) == ("approved", _SUGGESTED, "normal", None)
    assert day is None  # the invented text names no date
    assert await _audit() == [("add", "document", f"job:{job_id}", "applied", "approved")]
    assert "Aprobado." in shown


async def test_what_the_owner_types_is_what_is_approved(owner: int) -> None:
    job_id = await _seed_job()

    code, _lines = await _run(
        _request("review", job_id), "Mi informe", "sensitive", "3 de marzo de 2026", "SI"
    )

    assert code == 0
    state, title, level, day, *_ = _job_row(job_id)
    assert (state, title, level, day) == ("approved", "Mi informe", "sensitive", "2026-03-03")


async def test_a_document_with_no_date_can_be_said_to_have_none(owner: int) -> None:
    job_id = await _seed_job(pages=("Control del 12 de noviembre de 2026. " + _prose(2),))
    script = _Script("", "", "sin fecha", "SI")

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 0
    assert any("12 de noviembre de 2026" in prompt for prompt in script.prompts)  # the suggestion
    assert _job_row(job_id)[3] is None
    assert "Aprobado." in _shown(lines)


async def test_enter_takes_the_date_the_first_pages_suggest(owner: int) -> None:
    job_id = await _seed_job(pages=("Control del 12 de noviembre de 2026. " + _prose(2),))

    code, _lines = await _run(_request("review", job_id), "", "", "", "SI")

    assert code == 0
    assert _job_row(job_id)[3] == "2026-11-12"


async def test_without_si_nothing_is_approved(owner: int) -> None:
    job_id = await _seed_job()

    code, lines = await _run(_request("review", job_id), "", "", "", "no")

    assert code == 1
    assert "Operación cancelada." in lines
    assert _state(job_id) == "read"
    assert await _audit() == []


async def test_a_dry_run_approves_nothing(owner: int) -> None:
    job_id = await _seed_job()

    code, lines = await _run(_request("review", job_id, dry_run=True), "", "", "")

    assert code == 1
    assert "Prueba en seco: no se escribió nada." in lines
    assert _state(job_id) == "read"


async def test_a_job_that_is_not_waiting_for_review_is_refused_and_audited(owner: int) -> None:
    queued = await _seed_job(state=JobState.QUEUED)

    code, lines = await _run(_request("review", queued))

    assert code == 1
    assert "Ese trabajo no está esperando revisión" in _shown(lines)
    assert await _audit() == [("add", "document", f"job:{queued}", "refused", "state")]


async def test_review_without_a_job_a_flag_asks_for_one(owner: int) -> None:
    code, lines = await _run(_request("review"))

    assert code == 1
    assert "review necesita el número del trabajo" in _shown(lines)


async def test_review_without_a_job_never_asks_the_pin(owner: int) -> None:
    """The missing number costs no PIN attempt and leaves no audit row (Plan 0095, F-2)."""
    lines: list[str] = []
    secrets = _Script("x", "x", "x")

    code = await run_admin_command(
        _request("review"),
        read_text=_Script(),
        read_secret=secrets,
        write_text=lines.append,
        now=_NOW,
    )

    assert code == 1
    assert "review necesita el número del trabajo" in _shown(lines)
    assert secrets.prompts == []
    assert await _audit() == []


@pytest.mark.parametrize("batch", [{"all_jobs": True}, {"rereads": True}], ids=["all", "rereads"])
async def test_a_batch_has_no_number_and_still_asks_the_pin(
    owner: int, batch: dict[str, bool]
) -> None:
    secrets = _Script(_PIN, _PIN, _PIN)

    await run_admin_command(
        _request("review", **batch),
        read_text=_Script("", ""),
        read_secret=secrets,
        write_text=lambda _line: None,
        now=_NOW,
    )

    assert len(secrets.prompts) == 1


async def test_hostile_text_in_a_name_a_page_or_an_answer_never_reaches_the_terminal_raw(
    owner: int,
) -> None:
    """T2: escape sequences and bidi marks are removed from everything printed from a file."""
    name = f"inf{_ESC}]0;PWNED{_BEL}orme{_ESC}[2J canario{_RLO}fdp.pdf"
    page = f"{_ESC}[31mrojo{_ESC}[0m {_RLO}al reves{_BEL} " + _prose(2)
    job_id = await _seed_job(name, (page,))
    typed = f"{_ESC}[2Jtitulo{_BEL} nuevo"

    code, lines = await _run(_request("review", job_id), typed, "", "", "SI")

    shown = _shown(lines)
    assert code == 0
    for bad in (_ESC, _BEL, _RLO):
        assert bad not in shown
    assert "rojo" in shown  # the text stays, only the controls go
    assert _job_row(job_id)[1] == "titulo nuevo"  # and so does the stored title


async def test_a_text_that_holds_a_code_ends_the_job_and_shows_only_the_reason(
    owner: int,
) -> None:
    """T8: the text is refused as a whole; nothing of it is shown or kept."""
    job_id = await _seed_job(pages=("La clave del wifi: zorro4821.",))

    code, lines = await _run(_request("review", job_id), "", "", "", "SI")

    shown = _shown(lines)
    assert code == 1
    assert HOLDS_A_CODE in lines
    assert "zorro4821" not in shown
    assert "wifi" not in shown
    assert "Primeras líneas" not in shown
    state, title, *_rest, reason, _now = _job_row(job_id)
    assert (state, title, reason) == ("refused", None, HOLDS_A_CODE)
    assert _units(job_id) == 0
    assert await _audit() == [("add", "document", f"job:{job_id}", "refused", "secret")]


async def test_the_audit_rows_and_the_logs_hold_no_name_title_or_text(
    owner: int, caplog: pytest.LogCaptureFixture
) -> None:
    """T9: ids and closed words only."""
    caplog.set_level(logging.DEBUG)
    job_id = await _seed_job(_COPY_NAMES[0], (_prose(5),))

    code, _lines = await _run(_request("review", job_id), "Titulo zzsecreto", "", "", "SI")

    assert code == 0
    await _seed_job(pages=("La clave del wifi: zorro4821.",))
    await _run(_request("review", job_id + 1), "", "", "", "SI")
    dumped = (repr(_sql("SELECT * FROM admin_audit")) + caplog.text).lower()
    for secret in ("canario", "informe", "zzsecreto", "el alfa", "zorro4821", "wifi", "(1)"):
        assert secret not in dumped


# --- the near duplicate and the version question (D-25, D-33) ------------------------------------


async def test_a_text_close_to_a_stored_one_is_said_and_names_only_the_source(owner: int) -> None:
    stored = await _stored(owner, "Otro papel", _prose(1))
    job_id = await _seed_job("balance.pdf", (_prose(1),))

    code, lines = await _run(_request("review", job_id), "guardar aparte", "Balance", "", "", "SI")

    assert code == 0
    assert near_duplicate_line(NearDuplicate(stored, 100)) in lines


async def test_a_different_text_gets_the_no_near_duplicate_line(owner: int) -> None:
    await _stored(owner, "Otro papel", _prose(1))
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    code, lines = await _run(_request("review", job_id), "", "", "", "SI")

    assert code == 0
    assert near_duplicate_line(None) in lines


@pytest.mark.parametrize("name", [_NAME, *_COPY_NAMES])
@pytest.mark.parametrize("same_content", [True, False])
async def test_a_copy_of_a_stored_name_asks_whether_it_is_a_new_version(
    owner: int, name: str, same_content: bool
) -> None:
    """Same base name, same or different content: the owner decides, and replacing keeps the title."""
    stored = await _stored(owner, _TITLE, _prose(1))
    job_id = await _seed_job(name, (_prose(1 if same_content else 2),))
    script = _Script("reemplazar", "", "SI")

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 0, _shown(lines)
    assert f"¿Es una versión nueva de [{stored}] {_TITLE}?" in script.prompts[0]
    state, title, level, _day, replaces, *_ = _job_row(job_id)
    assert (state, title, level, replaces) == ("approved", _TITLE, "normal", stored)
    assert await _audit() == [
        ("add", "document", f"job:{job_id}", "applied", f"approved_replace:{stored}")
    ]
    assert not any(p.startswith("Título") for p in script.prompts)  # kept, not asked


async def test_keeping_a_copy_apart_asks_for_a_title_that_is_free(owner: int) -> None:
    await _stored(owner, _TITLE, _prose(1))
    job_id = await _seed_job(_COPY_NAMES[0], (_prose(2),))
    script = _Script("guardar aparte", "", "", "", "SI")

    code, _lines = await _run(_request("review", job_id), script=script)

    assert code == 0
    state, title, *_ = _job_row(job_id)
    assert state == "approved"
    assert str(title).casefold() != _TITLE.casefold()  # the suggestion is not the stored title
    assert _job_row(job_id)[4] is None


async def test_an_answer_that_is_neither_version_word_is_asked_again_then_given_up(
    owner: int,
) -> None:
    await _stored(owner, _TITLE, _prose(1))
    job_id = await _seed_job(_COPY_NAMES[0], (_prose(2),))

    code, lines = await _run(_request("review", job_id), "tal vez", "quizá", "no sé")

    shown = _shown(lines)
    assert code == 1
    assert shown.count("Responde reemplazar o guardar aparte.") == 3
    assert "Demasiados intentos" in shown
    assert _state(job_id) == "read"


# --- the title: free, readable and short (T5) ----------------------------------------------------


@pytest.mark.parametrize(
    "typed", [_TITLE, "INFORME CANARIO", "Informe canarío", " informe   canario "]
)
async def test_a_title_a_stored_document_already_has_is_refused_after_folding(
    owner: int, typed: str
) -> None:
    """T5: case, accents and spaces do not make a different title."""
    await _stored(owner, _TITLE, _prose(1))
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    code, lines = await _run(_request("review", job_id), typed, typed, typed)

    assert code == 1
    assert _shown(lines).count("Ya tienes un documento con ese título") == 3
    assert _state(job_id) == "read"


async def test_a_title_that_empties_when_cleaned_is_refused_and_a_long_one_too(owner: int) -> None:
    job_id = await _seed_job("balance.pdf", (_prose(2),))
    only_controls = f"{_ESC}[31m{_ESC}[0m{_BEL}"

    code, lines = await _run(
        _request("review", job_id), only_controls, "x" * 121, "Titulo corto", "", "", "SI"
    )

    shown = _shown(lines)
    assert code == 0
    assert "El título no tiene nada que se pueda leer" in shown
    assert "El título tiene como máximo 120 caracteres." in shown
    assert _job_row(job_id)[1] == "Titulo corto"


async def test_a_bad_level_or_date_is_asked_again(owner: int) -> None:
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    code, lines = await _run(
        _request("review", job_id), "", "secreto", "sensitive", "mañana", "3/3/2026", "SI"
    )

    shown = _shown(lines)
    assert code == 0
    assert "El nivel es normal o sensitive." in shown
    assert "No entendí la fecha" in shown
    assert _job_row(job_id)[2:4] == ("sensitive", "2026-03-03")


async def test_a_title_taken_by_another_job_approved_meanwhile_is_refused_at_the_write(
    owner: int,
) -> None:
    """T5: the folded title is checked again inside the write transaction."""
    other = await _seed_job("otro.pdf", (_prose(3),))
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    def take_the_title() -> None:
        _sql(
            "UPDATE document_jobs SET state = 'approved', title = ?, level = 'normal' WHERE id = ?",
            "MI  Título",
            other,
        )

    script = _Script("mi título", "", "", "SI", on_confirm=take_the_title)

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 1
    assert "Ese título ya lo tiene otro documento" in _shown(lines)
    assert _state(job_id) == "read"
    assert await _audit() == [("add", "document", f"job:{job_id}", "refused", "title")]


# --- a job that changed between the display and SI (T4) ------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE document_jobs SET state = 'cancelled' WHERE id = {id}",
        "UPDATE document_jobs SET state = 'approved', title = 'Otro', level = 'normal' WHERE id = {id}",
        "UPDATE document_jobs SET file_sha256 = '{sha}' WHERE id = {id}",
        "UPDATE document_jobs SET units_done = units_done + 1 WHERE id = {id}",
    ],
    ids=["cancelled", "approved elsewhere", "another file", "other units"],
)
async def test_a_job_that_changed_after_the_display_is_not_approved(
    owner: int, change: str
) -> None:
    """T4: the approval is a compare-and-set on the state, the file and the units shown."""
    job_id = await _seed_job()

    def alter() -> None:
        _sql(change.format(id=job_id, sha="f" * 64))

    script = _Script("", "", "", "SI", on_confirm=alter)

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 1
    assert "Ese trabajo cambió; vuelve a revisarlo." in _shown(lines)
    assert _state(job_id) != "approved" or _job_row(job_id)[1] == "Otro"  # not by this review
    audit = await _audit()
    assert audit == [("add", "document", f"job:{job_id}", "refused", "changed")]


async def test_a_replaced_source_that_vanished_is_not_approved(owner: int) -> None:
    """T6: the source to replace is read again in the write transaction."""
    stored = await _stored(owner, _TITLE, _prose(1))
    job_id = await _seed_job(_COPY_NAMES[0], (_prose(2),))

    script = _Script(
        "reemplazar",
        "",
        "SI",
        on_confirm=lambda: _sql("DELETE FROM document_sources WHERE id = ?", stored),
    )

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 1
    assert "ya no existe" in _shown(lines)
    assert _state(job_id) == "read"
    assert await _audit() == [("add", "document", f"job:{job_id}", "refused", "source")]


async def test_a_re_read_of_a_source_that_is_not_the_owners_is_refused(owner: int) -> None:
    """T6: a re-read replaces one of the owner's own stored sources, or nothing."""
    stranger = await _person("Otro Canario")
    foreign = await _stored(stranger, "Papel ajeno", _prose(4))
    job_id = await _seed_job("papel.pdf", (_prose(2),), replaces=foreign)

    code, lines = await _run(_request("review", job_id), "", "", "", "SI")

    assert code == 1
    assert "ya no existe" in _shown(lines)
    assert _state(job_id) == "read"
    assert await _audit() == [("add", "document", f"job:{job_id}", "refused", "source")]


async def test_a_re_read_keeps_the_title_and_level_of_the_source_it_replaces(owner: int) -> None:
    stored = await _stored(owner, "Papel guardado", _prose(1))
    job_id = await _seed_job("papel.pdf", (_prose(2),), replaces=stored)
    script = _Script("", "SI")

    code, lines = await _run(_request("review", job_id), script=script)

    assert code == 0, _shown(lines)
    state, title, level, _day, replaces, *_ = _job_row(job_id)
    assert (state, title, level, replaces) == ("approved", "Papel guardado", "normal", stored)
    assert not any("versión nueva" in prompt for prompt in script.prompts)
    assert near_duplicate_line(None) not in lines  # a re-read is its own source: no comparison


# --- the batch: one table, one SI (D-23, D-32, T11) ----------------------------------------------


async def test_the_batch_approves_the_clean_jobs_with_one_si_and_leaves_out_the_rest(
    owner: int,
) -> None:
    stored = await _stored(owner, _TITLE, _prose(1))
    clean_one = await _seed_job("balance enero.pdf", (_prose(2),))
    clean_two = await _seed_job("balance febrero.pdf", (_prose(3),))
    version = await _seed_job(
        _COPY_NAMES[0], (_prose(4),)
    )  # may be a new version of the stored one
    near = await _seed_job("otro nombre.pdf", (_prose(1),))  # close to the stored text
    coded = await _seed_job("clave.pdf", ("La clave del wifi: zorro4821.",))
    script = _Script("SI")

    code, lines = await _run(_request("review", all_jobs=True), script=script)

    shown = _shown(lines)
    assert code == 0, shown
    assert script.prompts == ["Escribe SI para confirmar: "]  # one confirmation for the batch
    assert "Se aprobarán 2 trabajos." in shown
    assert (_state(clean_one), _state(clean_two)) == ("approved", "approved")
    assert _job_row(clean_one)[1] == "balance enero"
    assert _state(version) == "read"
    assert _state(near) == "read"
    assert _state(coded) == "read"  # the batch never ends a job: the owner reviews it alone
    for left in (version, near, coded):
        assert f"Fuera del lote [{left}]" in shown
    assert f"docs review {near}" in shown
    audit = await _audit()
    assert sorted(a for a in audit if a[3] == "applied") == sorted(
        ("add", "document", f"job:{j}", "applied", "approved") for j in (clean_one, clean_two)
    )
    assert stored  # the stored source stays untouched by a batch


async def test_the_batch_needs_the_pin_and_si(owner: int) -> None:
    """T11: a batch asks the PIN and SI like a single review."""
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    code_pin, lines_pin = await _run(_request("review", all_jobs=True), "SI", pin="000000")
    code_no, lines_no = await _run(_request("review", all_jobs=True), "no")

    assert (code_pin, code_no) == (1, 1)
    assert "Sin verificación de la persona titular" in _shown(lines_pin)
    assert "Operación cancelada." in lines_no
    assert _state(job_id) == "read"


async def test_the_batch_leaves_out_two_jobs_that_would_share_a_title(owner: int) -> None:
    first = await _seed_job("balance.pdf", (_prose(2),))
    second = await _seed_job("Balance.pdf", (_prose(3),))

    code, lines = await _run(_request("review", all_jobs=True), "SI")

    shown = _shown(lines)
    assert code == 0
    assert (_state(first), _state(second)) == ("read", "read")
    assert "su título se repite en el lote" in shown


async def test_the_batch_leaves_out_a_job_whose_title_is_taken(owner: int) -> None:
    """The stored title «Balance 2» is no version candidate of «balance (2).pdf» (its base is
    «balance»): only the title guard keeps the batch from storing two documents with one title."""
    await _stored(owner, "Balance 2", _prose(1))
    job_id = await _seed_job("balance (2).pdf", (_prose(2),))

    code, lines = await _run(_request("review", all_jobs=True), "SI")

    shown = _shown(lines)
    assert code == 0
    assert _state(job_id) == "read"
    assert f"Fuera del lote [{job_id}]: su título ya lo tiene otro documento" in shown
    assert "versión nueva" not in shown  # the title path, not the version-candidate one


async def test_the_batch_counts_the_title_of_a_job_approved_and_not_yet_stored(
    owner: int,
) -> None:
    """Q-I2: the planning and the write guard use the same set of folded titles."""
    holder = await _seed_job("otro papel.pdf", (_prose(3),))
    _sql(
        "UPDATE document_jobs SET state = 'approved', title = ?, level = 'normal' WHERE id = ?",
        "BALANCE",
        holder,
    )
    job_id = await _seed_job("balance.pdf", (_prose(2),))

    code, lines = await _run(_request("review", all_jobs=True), "SI")

    shown = _shown(lines)
    assert code == 0
    assert _state(job_id) == "read"
    assert f"Fuera del lote [{job_id}]: su título ya lo tiene otro documento" in shown
    assert "Se aprobarán" not in shown


async def test_rereads_are_approved_together_and_only_by_their_own_flag(owner: int) -> None:
    stored = await _stored(owner, "Papel guardado", _prose(1))
    reread = await _seed_job("papel.pdf", (_prose(2),), replaces=stored)
    plain = await _seed_job("balance.pdf", (_prose(3),))

    code_all, lines_all = await _run(_request("review", all_jobs=True), "SI")
    code_re, lines_re = await _run(_request("review", rereads=True), "SI")

    assert (code_all, code_re) == (0, 0)
    assert (_state(plain), _state(reread)) == ("approved", "approved")
    assert "Hay 1 re-lecturas" in _shown(lines_all)  # the plain batch points at --rereads
    _, title, level, _day, replaces, *_rest = _job_row(reread)
    assert (title, level, replaces) == ("Papel guardado", "normal", stored)
    assert any("re-lectura: antes" in line for line in lines_re)


async def test_a_batch_job_that_changed_before_the_write_is_reported_and_the_rest_go_on(
    owner: int,
) -> None:
    """T4 per job: one lost job does not stop the others, and each has its own audit row."""
    kept = await _seed_job("balance.pdf", (_prose(2),))
    lost = await _seed_job("gasto.pdf", (_prose(3),))
    script = _Script(
        "SI",
        on_confirm=lambda: _sql("UPDATE document_jobs SET state = 'cancelled' WHERE id = ?", lost),
    )

    code, lines = await _run(_request("review", all_jobs=True), script=script)

    shown = _shown(lines)
    assert code == 1
    assert f"[{lost}] Ese trabajo cambió" in shown
    assert "Aprobados 1 trabajos." in shown
    assert _state(kept) == "approved"
    audit = await _audit()
    assert ("add", "document", f"job:{kept}", "applied", "approved") in audit
    assert ("add", "document", f"job:{lost}", "refused", "changed") in audit


async def test_a_batch_that_loses_every_job_does_not_say_it_approved_zero(owner: int) -> None:
    lost = await _seed_job("balance.pdf", (_prose(2),))
    script = _Script(
        "SI",
        on_confirm=lambda: _sql("UPDATE document_jobs SET state = 'cancelled' WHERE id = ?", lost),
    )

    code, lines = await _run(_request("review", all_jobs=True), script=script)

    shown = _shown(lines)
    assert code == 1
    assert f"[{lost}] Ese trabajo cambió" in shown
    assert "Aprobados" not in shown


async def test_an_empty_batch_says_so(owner: int) -> None:
    code, lines = await _run(_request("review", all_jobs=True))

    assert code == 0
    assert "No hay trabajos esperando revisión de ese tipo." in lines


# --- cancel and «now» (T10, T11) -----------------------------------------------------------------


async def test_cancel_ends_the_row_erases_the_text_and_leaves_the_folder_to_the_server(
    owner: int, tmp_path: Path
) -> None:
    """T10: the tool never touches queue/; the worker deletes the folder on its next tick."""
    job_id = await _seed_job()
    folder = tmp_path / "documents" / "queue" / str(job_id)
    folder.mkdir(parents=True)
    (folder / "file.bin").write_bytes(b"x")

    code, lines = await _run(_request("cancel", job_id), "SI")

    shown = _shown(lines)
    assert code == 0
    assert "Cancelado." in shown
    state = _job_row(job_id)[0]
    assert state == "cancelled"
    assert _units(job_id) == 0
    assert _sql("SELECT file_name FROM document_jobs WHERE id = ?", job_id) == [(None,)]
    assert (folder / "file.bin").is_file()  # untouched by the owner's tool
    assert await _audit() == [("delete", "document", f"job:{job_id}", "applied", "cancelled")]


async def test_cancel_needs_the_pin_and_si(owner: int) -> None:
    """T11."""
    job_id = await _seed_job()

    code_pin, _ = await _run(_request("cancel", job_id), "SI", pin="000000")
    code_no, lines = await _run(_request("cancel", job_id), "no")

    assert (code_pin, code_no) == (1, 1)
    assert "Operación cancelada." in lines
    assert _state(job_id) == "read"
    assert await _audit() == [("delete", "document", f"job:{job_id}", "refused", "pin")]


async def test_cancel_of_a_job_the_server_is_storing_is_refused_and_the_job_stays(
    owner: int,
) -> None:
    """Plan 0093 Task 8: the store's claim wins the race against the owner's cancel."""
    job_id = await _seed_job()
    _sql(
        "UPDATE document_jobs SET state = 'approved', title = 'Informe canario', "
        "level = 'normal', storing = 1 WHERE id = ?",
        job_id,
    )

    code, lines = await _run(_request("cancel", job_id), "SI")

    assert code == 1
    assert "Ese trabajo ya se está guardando." in _shown(lines)
    assert _state(job_id) == "approved"
    assert _units(job_id) == 1  # nothing was erased
    assert await _audit() == [("delete", "document", f"job:{job_id}", "refused", "storing")]


async def test_cancel_of_a_job_that_is_not_live_is_refused(owner: int) -> None:
    job_id = await _seed_job()
    await _run(_request("cancel", job_id), "SI")

    code, lines = await _run(_request("cancel", job_id), "SI")

    assert code == 1
    assert "Ese trabajo no está en la cola" in _shown(lines)


async def test_now_marks_a_queued_job_to_be_read_at_once_after_the_pin_and_si(owner: int) -> None:
    """T11."""
    job_id = await _seed_job(state=JobState.QUEUED, lane=Lane.HEAVY)

    code_pin, _ = await _run(_request("queue", now_job=job_id), "SI", pin="000000")
    code_no, _lines = await _run(_request("queue", now_job=job_id), "no")
    assert (code_pin, code_no) == (1, 1)
    assert _job_row(job_id)[6] == 0

    code, lines = await _run(_request("queue", now_job=job_id), "SI")

    assert code == 0
    assert "Marcado." in _shown(lines)
    assert _job_row(job_id)[6] == 1
    audit = await _audit()
    assert ("change", "document", f"job:{job_id}", "applied", "now") in audit
    assert ("change", "document", f"job:{job_id}", "refused", "pin") in audit


async def test_now_for_a_job_already_read_is_refused(owner: int) -> None:
    job_id = await _seed_job()

    code, lines = await _run(_request("queue", now_job=job_id), "SI")

    assert code == 1
    assert "Ese trabajo no está esperando lectura" in _shown(lines)


# --- with the server up: no replay, no migration, no lock up front (T3) --------------------------


@pytest.mark.parametrize(
    "request_",
    [
        _request("queue"),
        _request("pending"),
        _request("review", 1),
        _request("review", all_jobs=True),
        _request("cancel", 1),
        _request("queue", now_job=1),
    ],
    ids=["queue", "pending", "review", "review-all", "cancel", "now"],
)
async def test_the_queue_actions_never_replay_the_register_never_migrate_and_never_lock_up_front(
    owner: int, monkeypatch: pytest.MonkeyPatch, request_: AdminRequest
) -> None:
    """T3: a second writer must not run what the server's own start-up runs."""
    called: list[str] = []

    async def forbidden(*_a: object, **_k: object) -> None:
        called.append("forbidden")

    monkeypatch.setattr(admin_cli, "replay_register", forbidden)
    monkeypatch.setattr(admin_cli, "check_db_available", forbidden)
    monkeypatch.setattr(db, "run_migrations", forbidden)
    await _seed_job()

    await _run(request_, "", "", "", "SI", "SI")

    assert called == []


async def test_a_docs_list_still_replays_the_register(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def replay() -> None:
        called.append("replay")

    monkeypatch.setattr(admin_cli, "replay_register", replay)

    await _run(AdminRequest(command="docs", action="list"))

    assert called == ["replay"]


async def test_a_database_behind_the_latest_schema_is_refused_without_migrating(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: the schema is read read-only, and a behind one is refused: this tool never migrates."""
    monkeypatch.setattr(db, "latest_schema_version", lambda: 10_000)

    code, lines = await _run(_request("queue"))

    assert code == 1
    assert "no está en la última versión" in _shown(lines)


async def test_a_lock_held_by_another_process_ends_in_a_closed_message_and_writes_nothing(
    owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T3: a lock held past the busy timeout is a closed message and exit 1, never a hang."""
    monkeypatch.setattr(db, "_BUSY_TIMEOUT_MS", 50)
    job_id = await _seed_job()
    caplog.set_level(logging.WARNING)
    locker = sqlite3.connect(settings.brain_db_path, isolation_level=None)

    def hold_the_lock() -> None:
        locker.execute("BEGIN IMMEDIATE")

    try:
        script = _Script("", "", "", "SI", on_confirm=hold_the_lock)
        code, lines = await _run(_request("review", job_id), script=script)
    finally:
        locker.close()

    assert code == 1
    assert "La base de datos está ocupada ahora; no se escribió nada." in _shown(lines)
    assert _state(job_id) == "read"
    assert await _audit() == []  # the audit row could not be written either: it is not invented
    refused = [r.getMessage() for r in caplog.records if "event=document.review" in r.getMessage()]
    assert refused == ["event=document.review outcome=refused reason=locked"]


# --- the fix round: levels, estimates, re-reads, the label, the narrow except, the quiet tool -----


async def _approved_line(lines: list[str], job_id: int) -> str:
    return next(line for line in lines if line.startswith(f"Se aprobará [{job_id}]"))


@pytest.mark.parametrize(
    "stored_level, job_level, approved",
    [
        ("normal", "sensitive", "sensitive"),
        ("sensitive", "normal", "sensitive"),
        ("normal", "normal", "normal"),
        ("sensitive", "sensitive", "sensitive"),
    ],
)
async def test_a_re_read_takes_the_stricter_level_and_says_it_before_si(
    owner: int,
    stored_level: document_store.DocumentLevel,
    job_level: document_store.DocumentLevel,
    approved: str,
) -> None:
    """SEC-I1: «reemplazar» never lowers a level; the summary line shows what SI approves."""
    stored = await _stored(owner, "Papel guardado", _prose(1), level=stored_level)
    job_id = await _seed_job("papel.pdf", (_prose(2),), replaces=stored, level=job_level)

    code, lines = await _run(_request("review", job_id), "", "SI")

    assert code == 0, _shown(lines)
    assert f"nivel {approved}" in await _approved_line(lines, job_id)
    assert _job_row(job_id)[2] == approved


async def test_a_new_version_answered_replace_takes_the_stricter_level_too(owner: int) -> None:
    stored = await _stored(owner, _TITLE, _prose(1), level="normal")
    job_id = await _seed_job(_COPY_NAMES[0], (_prose(2),), level="sensitive")

    code, lines = await _run(_request("review", job_id), "reemplazar", "", "SI")

    assert code == 0, _shown(lines)
    state, title, level, _day, replaces, *_ = _job_row(job_id)
    assert (state, title, level, replaces) == ("approved", _TITLE, "sensitive", stored)
    assert "nivel sensitive" in await _approved_line(lines, job_id)


async def test_the_rereads_batch_takes_the_stricter_level_per_row_and_shows_it(owner: int) -> None:
    up = await _stored(owner, "Papel uno", _prose(1), level="normal")
    keep = await _stored(owner, "Papel dos", _prose(5), level="sensitive")
    raised = await _seed_job("uno.pdf", (_prose(2),), replaces=up, level="sensitive")
    kept = await _seed_job("dos.pdf", (_prose(3),), replaces=keep, level="normal")

    code, lines = await _run(_request("review", rereads=True), "SI")

    shown = _shown(lines)
    assert code == 0, shown
    assert _job_row(raised)[2] == "sensitive"
    assert _job_row(kept)[2] == "sensitive"
    assert any(f"[{raised}]" in line and "nivel sensitive" in line for line in lines)
    assert any(f"[{kept}]" in line and "nivel sensitive" in line for line in lines)


async def test_the_rereads_rows_show_the_units_read(owner: int) -> None:
    """D-23: the owner sees the pages (or minutes) behind each row."""
    stored = await _stored(owner, "Papel guardado", _prose(1))
    job_id = await _seed_job("papel.pdf", (_prose(2), _prose(3), _prose(4)), replaces=stored)

    _code, lines = await _run(_request("review", rereads=True), "SI")

    row = next(line for line in lines if line.startswith(f"  [{job_id}]"))
    assert "3 unidades" in row


async def _seed_reading(lane: Lane, units_read: int, total: int = 4) -> int:
    job_id = await _seed_job(
        pages=tuple(_prose(n) for n in range(1, total + 1)), state=JobState.QUEUED, lane=lane
    )
    await db.open_db()
    try:
        await document_jobs.claim_next(frozenset({lane}))
        for index in range(units_read):
            await document_jobs.stage_unit(job_id, index, _prose(index + 1), 0.9)
    finally:
        await db.close_db()
        db._conn = None
    _sql(
        "UPDATE document_jobs SET created_at = ? WHERE id = ?",
        "2026-12-08T20:00:00.000000+00:00",  # sixteen hours before _NOW: it waited for the night
        job_id,
    )
    return job_id


async def test_a_heavy_job_waiting_for_the_night_shows_no_estimate_from_its_wait(
    owner: int,
) -> None:
    """Q-I1: the wait in the queue (16 h) must not be divided into the units read."""
    await _seed_reading(Lane.HEAVY, units_read=0)

    _code, lines = await _run(_request("queue"))

    shown = _shown(lines)
    assert "espera la ventana nocturna" in shown
    assert "faltan unos" not in shown


async def test_a_heavy_job_being_read_has_no_estimate_either(owner: int) -> None:
    """Q-I1: no column keeps when reading started, so the heavy lane never gets an estimate."""
    await _seed_reading(Lane.HEAVY, units_read=1)

    _code, lines = await _run(_request("queue"))

    shown = _shown(lines)
    assert "sin estimación (se lee de noche)" in shown
    assert "faltan unos" not in shown
    assert "espera la ventana nocturna" not in shown


@pytest.mark.parametrize("units_read", [0, 1])
async def test_a_heavy_job_marked_now_is_not_said_to_wait_for_the_night(
    owner: int, units_read: int
) -> None:
    """The owner asked for it now: the worker reads it outside the window, so no «de noche»."""
    job_id = await _seed_reading(Lane.HEAVY, units_read=units_read)
    _sql("UPDATE document_jobs SET read_now = 1 WHERE id = ?", job_id)

    _code, lines = await _run(_request("queue"))

    row = next(line for line in lines if line.startswith(f"  [{job_id}]"))
    assert "de noche" not in row
    assert "ventana nocturna" not in row
    assert "leyendo ahora" in row
    assert "faltan unos" not in row  # the wait for the night is not a speed


async def test_a_queued_heavy_job_marked_now_says_it_waits_its_turn(owner: int) -> None:
    job_id = await _seed_job(state=JobState.QUEUED, lane=Lane.HEAVY)
    _sql("UPDATE document_jobs SET read_now = 1 WHERE id = ?", job_id)

    _code, lines = await _run(_request("queue"))

    row = next(line for line in lines if line.startswith(f"  [{job_id}]"))
    assert "espera su turno" in row
    assert "ventana nocturna" not in row
    assert "marcado para ahora" in row


async def test_a_light_job_still_gets_its_estimate(owner: int) -> None:
    await _seed_reading(Lane.LIGHT, units_read=1)

    _code, lines = await _run(_request("queue"))

    assert "faltan unos" in _shown(lines)


async def test_a_second_reread_of_one_source_is_refused_with_its_own_message(owner: int) -> None:
    """SEC-M4: two approved jobs must not replace the same source."""
    stored = await _stored(owner, "Papel guardado", _prose(1))
    first = await _seed_job("papel.pdf", (_prose(2),), replaces=stored)
    second = await _seed_job("papel otra vez.pdf", (_prose(3),), replaces=stored)

    code_first, _ = await _run(_request("review", first), "", "SI")
    code_second, lines = await _run(_request("review", second), "", "SI")

    assert (code_first, code_second) == (0, 1)
    assert "Ya hay otra relectura de ese documento esperando." in _shown(lines)
    assert (_state(first), _state(second)) == ("approved", "read")
    assert ("add", "document", f"job:{second}", "refused", "reread") in await _audit()


async def test_the_rereads_batch_leaves_out_the_second_reread_of_one_source(owner: int) -> None:
    stored = await _stored(owner, "Papel guardado", _prose(1))
    first = await _seed_job("papel.pdf", (_prose(2),), replaces=stored)
    second = await _seed_job("papel otra vez.pdf", (_prose(3),), replaces=stored)

    code, lines = await _run(_request("review", rereads=True), "SI")

    shown = _shown(lines)
    assert code == 0, shown
    assert (_state(first), _state(second)) == ("approved", "read")
    assert f"Fuera del lote [{second}]: ya hay otra relectura de ese documento esperando" in shown


async def test_a_bad_actor_label_is_refused_before_the_missing_number(owner: int) -> None:
    code, lines = await _run(AdminRequest(command="docs", action="review", actor_label="a" * 81))

    assert code == 1
    assert "La etiqueta de quien administra" in _shown(lines)
    assert "review necesita el número" not in _shown(lines)


async def test_a_bad_actor_label_is_refused_before_the_pin_is_asked(owner: int) -> None:
    lines: list[str] = []
    secrets = _Script("x", "x", "x")
    job_id = await _seed_job()
    request = AdminRequest(command="docs", action="review", row_id=job_id, actor_label="a" * 81)

    code = await run_admin_command(
        request,
        read_text=_Script("", "", "", "SI"),
        read_secret=secrets,
        write_text=lines.append,
        now=_NOW,
    )

    assert code == 1
    assert secrets.prompts == []  # the PIN was never asked
    assert "La etiqueta de quien administra" in _shown(lines)
    assert "a" * 81 not in _shown(lines)
    assert _state(job_id) == "read"
    assert await _audit() == []


async def test_a_value_error_that_is_a_bug_is_not_reported_as_a_changed_job(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the compare-and-set miss («cambió») is a lost race; any other error surfaces."""
    from server.memory import admin_docs_queue  # noqa: PLC0415 - the one test that patches it

    async def broken(*_a: object, **_k: object) -> None:
        raise ValueError("fallo canario")

    monkeypatch.setattr(admin_docs_queue, "approve", broken)
    job_id = await _seed_job()

    _code, lines = await _run(_request("review", job_id), "", "", "", "SI")

    assert "Ese trabajo cambió" not in _shown(lines)
    assert ("add", "document", f"job:{job_id}", "refused", "changed") not in await _audit()
    assert _state(job_id) == "read"


async def test_a_near_duplicate_is_looked_for_only_among_the_owners_own_sources(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-M5: another person's text is never compared, so its id can never be shown."""

    async def forbidden() -> object:
        raise AssertionError("the review must not walk every owner's rows")

    monkeypatch.setattr(document_store, "sections_for_export", forbidden)
    other = await _person("Otra Canaria")
    await _stored(other, "Papel ajeno", _prose(1))
    await _stored(owner, "Papel propio", _prose(7))
    job_id = await _seed_job("balance.pdf", (_prose(1),))

    code, lines = await _run(_request("review", job_id), "", "", "", "SI")

    assert code == 0, _shown(lines)
    assert near_duplicate_line(None) in lines


async def test_the_owners_tool_runs_no_optimize_and_no_checkpoint(
    owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-M3: a second process beside the server writes its one transaction and nothing else."""
    import aiosqlite  # noqa: PLC0415 - only this test spies on the connection

    reading = await _seed_job("otro.pdf", (_prose(2),))
    queued = await _seed_job(state=JobState.QUEUED)
    statements: list[str] = []
    real_execute = aiosqlite.Connection.execute

    async def spy(self: aiosqlite.Connection, sql: str, *args: object) -> aiosqlite.Cursor:
        statements.append(sql)
        return await real_execute(self, sql, *args)

    monkeypatch.setattr(aiosqlite.Connection, "execute", spy)

    for request, answers in (
        (_request("queue"), ()),
        (_request("cancel", queued), ("SI",)),
        (_request("review", reading), ("", "", "", "SI")),
    ):
        code, lines = await _run(request, *answers)
        assert code == 0, _shown(lines)

    assert statements  # the spy saw the commands
    assert [s for s in statements if "optimize" in s.lower()] == []
    assert [s for s in statements if "wal_checkpoint" in s.lower()] == []
    assert _state(queued) == "cancelled"
