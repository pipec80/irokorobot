"""`iroko-admin docs add | list | remove` (Plan 0088 Task B3, D-16, D-19): the owner's documents.

Through ``run_admin_command``: the PIN first, then the extraction, the level, what was found and
``SI``; one audit row per attempt (``document``), never a title or a text. Ollama is a double
(down unless a test says otherwise). Canary files and an invented PIN only.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import errno
import hashlib
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from server.admin_cli import AdminRequest, run_admin_command
from server.cognition.pin_credentials import hash_pin
from server.memory import (
    admin_docs,
    conversation_jobs,
    deletion_register,
    document_extract,
    document_originals,
    document_originals_owed,
    document_sections,
    document_store,
    document_titles,
)
from server.memory.admin_audit import list_admin_operations
from server.memory.declarative import upsert_entity
from server.memory.household_authorization import bootstrap_initial_owner
from server.memory.owner_credentials import save_owner_pin_credential
from server.settings import settings

from server import admin_cli, db

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = pytest.mark.integration

_NOW = "2026-11-23T12:00:00.000000+00:00"
_PIN = "482173"
_TITLE = "Manual zzcanario"
_BODY = "# Manual\n\nzzfiltro: gírelo a la izquierda.\n\n## Tambor\n\nzztambor limpio.\n"


class _Script:
    """A scripted reader: returns queued answers in order."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)

    def __call__(self, _prompt: str) -> str:
        return self.answers.pop(0)


def _down(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


def _up(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"embeddings": [[1.0] + [0.0] * 767], "prompt_eval_count": 5})


def _ollama(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    monkeypatch.setattr(
        admin_cli,
        "ollama_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


@pytest.fixture
async def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    """An owner with a PIN; the database closed, Ollama down."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "data" / "docs.db")
    monkeypatch.setattr(settings, "embedding_model", "canary-embed")
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "documentos")
    (tmp_path / "data").mkdir()
    _ollama(monkeypatch, _down)
    db._conn = None
    await db.open_db()
    await db.run_migrations()
    person = await upsert_entity(name="Canario", type="person")
    await bootstrap_initial_owner(person_entity_id=person, confirmed_person_entity_id=person)
    await save_owner_pin_credential(person_entity_id=person, credential=hash_pin(_PIN))
    await db.close_db()
    db._conn = None
    yield person
    await db.close_db()
    db._conn = None


@pytest.fixture
def manual(tmp_path: Path) -> Path:
    path = tmp_path / "manual.md"
    path.write_bytes(_BODY.encode())
    return path


def _add(path: Path, *, level: str | None = "normal") -> AdminRequest:
    return AdminRequest(command="docs", action="add", file=path, title=_TITLE, level=level)


async def _run(request: AdminRequest, *answers: str, pin: str = _PIN) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = await run_admin_command(
        request,
        read_text=_Script(*answers),
        read_secret=_Script(pin, pin, pin),
        write_text=lines.append,
        now=_NOW,
    )
    return code, lines


async def _sources(owner: int) -> list[document_store.DocumentSource]:
    await db.open_db()
    try:
        return await document_store.sources_of(owner_entity_id=owner)
    finally:
        await db.close_db()


async def _audit() -> list[tuple[str, str, str | None, str, str | None]]:
    await db.open_db()
    try:
        rows = await list_admin_operations()
    finally:
        await db.close_db()
    return [
        (r.operation.value, r.target_kind.value, r.field_id, r.outcome.value, r.reason)
        for r in rows
    ]


async def test_add_without_the_pin_stores_nothing_and_audits_the_refusal(
    owner: int, manual: Path
) -> None:
    code, lines = await _run(_add(manual), "SI", pin="000000")

    assert code == 1
    assert await _sources(owner) == []
    assert await _audit() == [("add", "document", None, "refused", "pin")]
    assert not any("zzfiltro" in line for line in lines)


async def test_add_without_si_stores_nothing(owner: int, manual: Path) -> None:
    code, _ = await _run(_add(manual), "no")

    assert code == 1
    assert await _sources(owner) == []


async def test_add_with_pin_and_si_stores_one_source_and_one_clean_audit_row(
    owner: int, manual: Path
) -> None:
    code, lines = await _run(_add(manual), "SI")

    assert code == 0
    (source,) = await _sources(owner)
    assert (source.title, source.level, source.format, source.sections) == (
        _TITLE,
        "normal",
        "md",
        2,
    )
    assert any("zzfiltro" in line for line in lines)  # the first lines, this terminal only
    audit = await _audit()
    assert audit == [("add", "document", str(source.id), "applied", None)]
    assert _TITLE not in json.dumps(audit)


async def test_the_level_is_asked_when_no_flag_gives_it(owner: int, manual: Path) -> None:
    code, _ = await _run(_add(manual, level=None), "sensitive", "SI")

    assert code == 0
    assert [s.level for s in await _sources(owner)] == ["sensitive"]


async def test_a_document_holding_a_code_is_refused(owner: int, tmp_path: Path) -> None:
    path = tmp_path / "wifi.txt"
    path.write_bytes(b"La clave del wifi: zorro4821.")

    code, lines = await _run(_add(path), "SI")

    assert code == 1
    assert "Este documento tiene una clave o un código; no lo guardo." in lines
    assert await _sources(owner) == []
    assert await _audit() == [("add", "document", None, "refused", "secret")]


_IBAN = "DE89 3704 0044 0532 0130 00"  # a documentation sample, not an account


def _long_canary(monkeypatch: pytest.MonkeyPatch) -> None:
    """``extract_text`` replaced by a 150-page canary: 100 text pages (the first holds an IBAN),
    45 sure OCR pages, 3 doubtful ones and 2 empty ones, every page with the same running header."""
    header = "Clínica Canario · Manual"
    pages: list[str] = []
    confidences: list[float | None] = []
    for number in range(1, 151):
        if number > 148:
            pages.append("")
            confidences.append(None)
            continue
        extra = f" Cuenta {_IBAN}." if number == 1 else ""
        tag = "".join(chr(ord("a") + int(digit)) for digit in str(number))  # letters, no digits
        body = (
            f"zzinicio {tag} del canario.",  # the edge lines are unique and have no digits
            f"zzhoja {number} gire el filtro.{extra}",
            f"zzdosis {number} cada ocho horas.",
            f"zzfin {tag} del canario.",
            f"zzcierre {tag}.",
        )
        pages.append("\n".join((header, *body)))
        confidences.append(None if number <= 100 else (1.0 if number <= 145 else 0.30))
    text = document_extract.ExtractedText(
        format="pdf", pages=tuple(pages), confidences=tuple(confidences)
    )

    def extract(_path: Path, *, progress: Callable[[int, int], None] | None = None) -> object:
        return text

    monkeypatch.setattr(admin_docs, "extract_text", extract)


async def test_the_report_before_si_counts_what_the_reading_found_and_never_a_text(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_canary(monkeypatch)
    path = tmp_path / "manual150.pdf"
    path.write_bytes(b"%PDF-1.7 zz")

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Páginas: 100 con texto, 48 leídas por OCR, 2 vacías, 3 dudosas." in lines
    # The exact header keeps its first page: 147 of its 148 copies go (F4a).
    assert "Líneas repetidas quitadas: 147." in lines
    assert "Quité 1 sección porque tenía una clave o un código." in lines
    assert any(line.startswith("Lectura: ") for line in lines)
    assert any("147 secciones" in line for line in lines)
    assert "DE89" not in "\n".join(lines)  # not even in the first lines it previews
    assert lines.index("Quité 1 sección porque tenía una clave o un código.") < next(
        i for i, line in enumerate(lines) if line.startswith("Formato:")
    )


async def test_a_flagged_section_is_dropped_and_every_other_one_stored(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_canary(monkeypatch)
    path = tmp_path / "manual150.pdf"
    path.write_bytes(b"%PDF-1.7 zz")

    code, _lines = await _run(_add(path), "SI")

    assert code == 0
    (source,) = await _sources(owner)
    assert source.sections == 147  # 148 pages with text, one of them dropped
    await db.open_db()
    try:
        cursor = await db.get_conn().execute(
            "SELECT count(*) FROM document_sections WHERE body LIKE '%DE89%'"
        )
        row = await cursor.fetchone()
        await cursor.close()
    finally:
        await db.close_db()
    assert row is not None
    assert row[0] == 0


async def test_the_audit_row_holds_the_dropped_count_and_no_text(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_canary(monkeypatch)
    path = tmp_path / "manual150.pdf"
    path.write_bytes(b"%PDF-1.7 zz")

    assert (await _run(_add(path), "SI"))[0] == 0

    (source,) = await _sources(owner)
    audit = await _audit()
    assert audit == [("add", "document", str(source.id), "applied", "dropped_sections:1")]
    assert "DE89" not in json.dumps(audit)


_SPLIT = "La clave del wifi es\n\nZorro4821 y nada más.\n\nzzreceta tibia.\n\nzzhorno tibio."
_THREE_WAY = "zzreceta tibia.\n\nla clave\n\ndel\n\nwifi es Zorro4821\n\nzzhorno tibio."


async def test_a_secret_split_across_two_sections_drops_both_and_is_never_shown(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "receta.txt"
    path.write_bytes(_SPLIT.encode())

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Quité 2 secciones porque tenían una clave o un código." in lines
    assert any("zzreceta" in line for line in lines)  # the preview shows what was kept
    shown = "\n".join(lines)
    assert "Zorro4821" not in shown
    assert "La clave del wifi" not in shown  # not even as a first line of the dropped section
    (source,) = await _sources(owner)
    assert source.sections == 2
    assert (await _audit())[0][4] == "dropped_sections:2"


async def test_a_code_in_a_heading_is_dropped_and_never_shown_in_the_preview(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "wifi.md"
    path.write_bytes(
        b"# Clave del wifi: Zorro4821\n\nzzreceta tibia.\n\n# Horno\n\nzzhorno tibio.\n"
    )

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Quité 1 sección porque tenía una clave o un código." in lines
    assert "Zorro4821" not in "\n".join(lines)
    assert any("zzhorno" in line for line in lines)
    (source,) = await _sources(owner)
    assert source.sections == 1


async def test_a_value_after_a_flagged_sentence_is_dropped_and_never_previewed(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "notas.txt"
    path.write_bytes(
        b"Pin: 1234. La clave del wifi es la siguiente.\n\nZorro4821 y no la compartas.\n\n"
        b"zzhorno tibio."
    )

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Quité 2 secciones porque tenían una clave o un código." in lines
    assert "Zorro4821" not in "\n".join(lines)
    assert any("zzhorno" in line for line in lines)


async def test_a_value_after_an_edge_sentence_with_two_secret_words_is_never_previewed(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "notas.txt"
    path.write_bytes(
        b"La clave del wifi es Gato1234 y la clave del router es la siguiente.\n\n"
        b"Zorro4821 y nada.\n\nzzhorno tibio."
    )

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Quité 2 secciones porque tenían una clave o un código." in lines
    assert "Zorro4821" not in "\n".join(lines)


async def test_a_value_under_a_deeper_heading_is_never_previewed(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "notas.md"
    path.write_bytes(
        b"# Notas\n\nPin: 1234. La clave del wifi es la siguiente.\n\n"
        b"## Router\n\nZorro4821 y nada.\n\n## Horno\n\nzzhorno tibio.\n"
    )

    code, lines = await _run(_add(path), "SI")

    assert code == 0, lines
    assert "Zorro4821" not in "\n".join(lines)
    assert "Quité 2 secciones porque tenían una clave o un código." in lines


async def test_too_many_sections_is_audited_as_too_long(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_sections, "MAX_SECTIONS", 1)  # the manual has two sections

    code, lines = await _run(_add(manual), "SI")

    assert code == 1
    assert "Ese documento es demasiado largo; no lo guardo." in lines
    assert await _audit() == [("add", "document", None, "refused", "too_long")]


async def test_a_secret_only_the_whole_text_shows_refuses_the_document(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "receta.txt"
    path.write_bytes(_THREE_WAY.encode())

    code, lines = await _run(_add(path), "SI")

    assert code == 1
    assert "Este documento tiene una clave o un código; no lo guardo." in lines
    assert await _sources(owner) == []
    assert await _audit() == [("add", "document", None, "refused", "secret")]


async def test_fit_sections_gets_the_title_and_the_format_and_its_refusal_is_too_long(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    async def refusing(
        _client: object, _sections: object, *, title: str, stored_format: str
    ) -> list[object]:
        seen.update(title=title, stored_format=stored_format)
        raise document_extract.DocumentRefusedError(admin_docs.TOO_LONG)

    monkeypatch.setattr(admin_docs, "fit_sections", refusing)

    code, lines = await _run(_add(manual), "SI")

    assert code == 1
    assert seen == {"title": _TITLE, "stored_format": "md"}
    assert "Ese documento es demasiado largo; no lo guardo." in lines
    assert await _audit() == [("add", "document", None, "refused", "too_long")]
    assert await _sources(owner) == []


async def test_an_unreadable_format_is_refused_with_its_reason(owner: int, tmp_path: Path) -> None:
    path = tmp_path / "carta.rtf"
    path.write_bytes(b"{\\rtf1 zz}")

    code, lines = await _run(_add(path), "SI")

    assert code == 1
    assert "Ese formato todavía no lo leo." in lines
    assert await _audit() == [("add", "document", None, "refused", "format")]


async def test_with_ollama_up_the_sections_are_embedded_at_once(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ollama(monkeypatch, _up)

    assert (await _run(_add(manual), "SI"))[0] == 0

    await db.open_db()
    try:
        assert await document_store.sections_without_vector(10) == []
    finally:
        await db.close_db()


async def test_list_shows_counts_and_levels_under_the_pin(owner: int, manual: Path) -> None:
    await _run(_add(manual), "SI")

    code, lines = await _run(AdminRequest(command="docs", action="list"))

    assert code == 0
    assert any("normal" in line and "md" in line and "2 secciones" in line for line in lines)
    assert (await _audit())[0] == ("list", "document", None, "applied", None)


async def test_remove_deletes_everything_and_its_register_line_replays_idempotently(
    owner: int, manual: Path
) -> None:
    await _run(_add(manual), "SI")
    (source,) = await _sources(owner)

    code, _ = await _run(AdminRequest(command="docs", action="remove", row_id=source.id), "SI")

    assert code == 0
    assert await _sources(owner) == []
    register = deletion_register.register_path().read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["kind"] for line in register] == ["document"]
    await db.open_db()
    try:
        cursor = await db.get_conn().execute(
            "SELECT (SELECT COUNT(*) FROM document_sections) "
            "+ (SELECT COUNT(*) FROM document_sections_fts_docsize) "
            "+ (SELECT COUNT(*) FROM document_sections_vec)"
        )
        assert (await cursor.fetchone()) == (0,)
        await cursor.close()
        assert await deletion_register.replay_register() == 0
    finally:
        await db.close_db()
    assert (await _audit())[0] == ("delete", "document", str(source.id), "applied", None)


async def test_remove_of_an_unknown_id_deletes_nothing(owner: int) -> None:
    code, lines = await _run(AdminRequest(command="docs", action="remove", row_id=999), "SI")

    assert code == 1
    assert "No hay un documento con ese id." in lines
    assert not deletion_register.register_path().exists()


async def test_the_job_fills_the_sections_left_without_a_vector(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run(_add(manual), "SI")
    monkeypatch.setattr(settings, "conversation_record_enabled", True)
    monkeypatch.setattr(settings, "documents_enabled", True)

    await db.open_db()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_up)) as client:
            await conversation_jobs.run_once(client, datetime(2026, 11, 23, 13, tzinfo=UTC))
        assert await document_store.sections_without_vector(10) == []
    finally:
        await db.close_db()


async def test_a_title_s_control_characters_are_not_stored(owner: int, manual: Path) -> None:
    request = AdminRequest(
        command="docs", action="add", file=manual, title="Manual\x1b[31m zz", level="normal"
    )

    assert (await _run(request, "SI"))[0] == 0

    (source,) = await _sources(owner)
    assert "\x1b" not in source.title


# --- the formats of R2b (Plan 0091 Task 8) ----------------------------------------------------


def _docx(path: Path) -> Path:
    import docx  # noqa: PLC0415 - only the tests that build a canary need it

    document = docx.Document()
    document.add_heading("Garantía qqlavaqq", level=1)
    document.add_paragraph("zzfiltro cada seis meses.")
    document.save(str(path))
    return path


async def test_add_of_a_word_file_shows_its_lines_and_stores_its_format(
    owner: int, tmp_path: Path
) -> None:
    code, lines = await _run(_add(_docx(tmp_path / "garantia.docx")), "SI")

    assert code == 0
    assert any(line.startswith("Formato: docx;") for line in lines)
    assert any("Garantía qqlavaqq" in line for line in lines)
    (source,) = await _sources(owner)
    assert source.format == "docx"
    assert source.sections >= 1  # final review C1: never stored empty


async def test_the_same_file_again_is_refused_before_it_is_read(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final review M1: a 750-page scan loaded twice must not be read for 40 minutes first."""
    path = _docx(tmp_path / "garantia.docx")
    assert (await _run(_add(path), "SI"))[0] == 0

    def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("read again")

    monkeypatch.setattr(admin_docs, "extract_text", never)
    code, lines = await _run(_add(path), "SI")

    assert code == 1
    assert "Ese archivo ya está guardado como documento." in lines
    audit = await _audit()
    assert len(audit) == 2
    assert ("add", "document", None, "refused", "exists") in audit


def _progressing(
    monkeypatch: pytest.MonkeyPatch, stored: document_extract.DocumentFileFormat, total: int
) -> None:
    """``extract_text`` replaced by one that reports *total* steps, then gives one page."""

    def extract(_path: Path, *, progress: Callable[[int, int], None] | None = None) -> object:
        assert progress is not None
        for done in range(total + 1):
            progress(done, total)
        return document_extract.ExtractedText(format=stored, pages=("zzleidozz canario",))

    monkeypatch.setattr(admin_docs, "extract_text", extract)


async def test_a_long_reading_prints_its_pages_as_it_goes(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _progressing(monkeypatch, "pdf", 3)
    path = tmp_path / "escaneado.pdf"
    path.write_bytes(b"%PDF-1.7 zz")

    code, lines = await _run(_add(path), "SI")

    assert code == 0
    assert [line for line in lines if line.startswith("Leyendo")] == [
        "Leyendo… página 1 de 3",
        "Leyendo… página 2 de 3",
        "Leyendo… página 3 de 3",
    ]


async def test_a_recording_prints_its_minutes_as_it_goes(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _progressing(monkeypatch, "audio", 2)
    path = tmp_path / "nota.opus"
    path.write_bytes(b"OggS zz")

    code, lines = await _run(_add(path), "SI")

    assert code == 0
    assert "Leyendo… minuto 2 de 2" in lines
    assert [s.format for s in await _sources(owner)] == ["audio"]


@pytest.mark.parametrize(
    "name, content, reason, code",
    [
        (
            "foto.heic",
            b"zz",
            "Esa foto está en HEIC; guárdala como JPG y vuelve a intentarlo.",
            "format",
        ),
        (
            "carta.docm",
            b"PK\x03\x04",
            "Ese archivo es de un Office antiguo o con macros; guárdalo como .docx o .xlsx y "
            "vuelve a intentarlo.",
            "format",
        ),
        (
            "carta.docx",
            b"\x89PNG\r\n\x1a\n\x00\x00",
            "Ese archivo no es lo que dice su extensión; no lo abro.",
            "file",
        ),
    ],
)
async def test_each_new_refusal_prints_its_reason_and_one_audit_row_without_content(
    owner: int, tmp_path: Path, name: str, content: bytes, reason: str, code: str
) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    exit_code, lines = await _run(_add(path), "SI")

    assert exit_code == 1
    assert reason in lines
    assert await _audit() == [("add", "document", None, "refused", code)]
    assert await _sources(owner) == []


# --- Plan 0093 Task 8: ``docs add`` keeps the original (O1, O4, O9) -------------------------------


def _kept_files() -> list[Path]:
    folder = settings.documents_dir / "originals"
    return sorted(folder.iterdir()) if folder.is_dir() else []


async def test_add_keeps_a_copy_of_the_original_and_leaves_the_owners_file_alone(
    owner: int, manual: Path
) -> None:
    code, _ = await _run(_add(manual), "SI")

    assert code == 0
    digest = hashlib.sha256(_BODY.encode()).hexdigest()
    (kept,) = _kept_files()
    assert kept.name == f"{digest}.md"  # the hash and the suffix, never the file's name
    assert kept.read_bytes() == _BODY.encode()
    assert manual.read_bytes() == _BODY.encode()  # the owner's file stays where it was
    assert not [p for p in kept.parent.iterdir() if p.name.endswith(".tmp")]


async def test_a_copy_that_fails_refuses_the_add_before_anything_is_stored(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "disco lleno")

    monkeypatch.setattr(admin_docs, "copy_original", full)

    code, lines = await _run(_add(manual), "SI")

    assert code == 1
    assert any("copia" in line for line in lines)
    assert await _sources(owner) == []
    assert await _audit() == [("add", "document", None, "refused", "original")]
    assert _kept_files() == []
    assert str(settings.documents_dir) not in " ".join(lines)


async def test_an_originals_folder_that_is_a_file_refuses_the_add(owner: int, manual: Path) -> None:
    settings.documents_dir.mkdir(parents=True)
    (settings.documents_dir / "originals").write_bytes(b"not a folder")

    code, _ = await _run(_add(manual), "SI")

    assert code == 1
    assert await _sources(owner) == []
    assert await _audit() == [("add", "document", None, "refused", "original")]


async def test_a_store_that_fails_takes_back_the_copy_this_run_made(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept_when_stored: list[int] = []

    async def broken(*_args: object, **_kwargs: object) -> int:
        kept_when_stored.append(len(_kept_files()))  # the copy exists before the store runs
        raise document_store.DocumentExistsError

    monkeypatch.setattr(admin_docs, "_store", broken)

    code, _ = await _run(_add(manual), "SI")

    assert code == 1
    assert kept_when_stored == [1]
    assert _kept_files() == []  # and the failed store took back what this run made


async def test_a_copy_already_kept_by_another_document_is_never_taken_back(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = settings.documents_dir / "originals"
    folder.mkdir(parents=True)
    digest = hashlib.sha256(_BODY.encode()).hexdigest()
    (folder / f"{digest}.md").write_bytes(_BODY.encode())  # kept earlier
    created: list[bool] = []
    real = admin_docs.copy_original

    def spy(root: Path, source: Path, sha256: str) -> admin_docs.CopiedOriginal:
        copied = real(root, source, sha256)
        created.append(copied.created)
        return copied

    async def broken(*_args: object, **_kwargs: object) -> int:
        raise document_store.DocumentExistsError

    monkeypatch.setattr(admin_docs, "copy_original", spy)
    monkeypatch.setattr(admin_docs, "_store", broken)

    await _run(_add(manual), "SI")

    assert created == [False]  # this run made no copy, so it has none to take back
    assert [p.name for p in _kept_files()] == [f"{digest}.md"]


async def test_the_title_comes_from_the_queues_rules_when_none_is_typed(
    owner: int, tmp_path: Path
) -> None:
    path = tmp_path / "Copia de informe_anual (2).md"
    path.write_bytes(_BODY.encode())
    request = AdminRequest(command="docs", action="add", file=path, title=None, level="normal")

    code, _ = await _run(request, "SI")

    assert code == 0
    (source,) = await _sources(owner)
    assert source.title == document_titles.suggest_title(path.name)
    assert "Copia" not in source.title


# --- `docs replace <id> <file>` (Plan 0093 Task 9, D-14): a new version, the old one forgotten ----

_OLD_BODY = "# Manual\n\nzzviejoz: el filtro antiguo.\n\n## Tambor\n\nzztamborviejoz sucio.\n"
_NEW_BODY = "# Manual\n\nzznuevoz: el filtro nuevo.\n\n## Tambor\n\nzztamboruevoz limpio.\n"
_DATED_BODY = "# Manual\n\nFecha del informe: 03/03/2026.\n\nzznuevoz: el filtro nuevo.\n"


def _replace(row_id: int, path: Path) -> AdminRequest:
    return AdminRequest(command="docs", action="replace", file=path, row_id=row_id)


def _file(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_bytes(body.encode())
    return path


async def _stored_old(
    owner: int, tmp_path: Path, *, level: str = "sensitive", body: str = _OLD_BODY
) -> document_store.DocumentSource:
    """The document a test replaces: added through ``docs add`` under the title ``_TITLE``."""
    assert (await _run(_add(_file(tmp_path, "viejo.md", body), level=level), "SI"))[0] == 0
    return (await _sources(owner))[0]


async def _document_dates() -> list[object]:
    await db.open_db()
    try:
        cursor = await db.get_conn().execute("SELECT document_date FROM document_sources")
        rows = await cursor.fetchall()
        await cursor.close()
    finally:
        await db.close_db()
    return [row[0] for row in rows]


def _database_bytes() -> bytes:
    path = settings.brain_db_path
    return b"".join(
        candidate.read_bytes()
        for candidate in path.parent.glob(path.name + "*")
        if candidate.is_file()
    )


async def test_replace_stores_the_new_text_keeps_title_and_level_and_forgets_the_old_one(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ollama(monkeypatch, _up)
    old = await _stored_old(owner, tmp_path)
    new_file = _file(tmp_path, "nuevo.md", _NEW_BODY)

    code, lines = await _run(_replace(old.id, new_file), "sin fecha", "SI")

    assert code == 0
    (new,) = await _sources(owner)
    assert new.id != old.id
    assert (new.title, new.level) == (_TITLE, "sensitive")  # D-14: nothing asked about either
    assert any("Documento reemplazado" in line for line in lines)
    await db.open_db()
    try:
        bodies = [
            row[0]
            for row in await (
                await db.get_conn().execute("SELECT body FROM document_sections")
            ).fetchall()
        ]
        counts = await (
            await db.get_conn().execute(
                "SELECT (SELECT COUNT(*) FROM document_sections_fts_docsize), "
                "(SELECT COUNT(*) FROM document_sections_vec), "
                "(SELECT COUNT(*) FROM document_sections)"
            )
        ).fetchone()
    finally:
        await db.close_db()
    assert all("zznuevoz" in body or "zztamboruevoz" in body for body in bodies)
    assert counts == (2, 2, 2)  # the old sections left no word row and no vector


async def test_replace_leaves_no_byte_of_the_old_text_in_the_file_or_the_log(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ollama(monkeypatch, _up)
    old = await _stored_old(owner, tmp_path)
    assert b"zzviejoz" in _database_bytes()  # the canary is there before

    code, _ = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "SI"
    )

    assert code == 0
    raw = _database_bytes()
    assert b"zzviejoz" not in raw
    assert b"zztamborviejoz" not in raw
    assert b"zznuevoz" in raw


async def test_replace_keeps_the_new_original_and_deletes_the_old_one(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)
    new_file = _file(tmp_path, "nuevo.md", _NEW_BODY)
    assert [p.name for p in _kept_files()] == [
        f"{hashlib.sha256(_OLD_BODY.encode()).hexdigest()}.md"
    ]

    code, _ = await _run(_replace(old.id, new_file), "sin fecha", "SI")

    assert code == 0
    assert [p.name for p in _kept_files()] == [
        f"{hashlib.sha256(_NEW_BODY.encode()).hexdigest()}.md"
    ]
    assert new_file.read_bytes() == _NEW_BODY.encode()  # the owner's file stays where it was


async def test_replace_asks_the_date_and_suggests_the_one_the_document_shows(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)
    prompts: list[str] = []
    answers = iter(["", "SI"])

    def read_text(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    code = await run_admin_command(
        _replace(old.id, _file(tmp_path, "nuevo.md", _DATED_BODY)),
        read_text=read_text,
        read_secret=_Script(_PIN, _PIN, _PIN),
        write_text=lambda _line: None,
        now=_NOW,
    )

    assert code == 0
    assert any("Fecha del documento [3 de marzo de 2026]" in prompt for prompt in prompts)
    assert await _document_dates() == ["2026-03-03"]


async def test_replace_takes_a_typed_date_and_never_stores_a_wrong_one(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    code, lines = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)),
        "ayer a la tarde",
        "5 de abril de 2026",
        "SI",
    )

    assert code == 0
    assert any("No entendí la fecha" in line for line in lines)
    assert await _document_dates() == ["2026-04-05"]


async def test_replace_gives_up_after_three_dates_nobody_understands_and_changes_nothing(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    code, _ = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "x", "y", "z", "SI"
    )

    assert code == 1
    assert [s.id for s in await _sources(owner)] == [old.id]
    assert len(_kept_files()) == 1  # the new file was never copied


async def test_replace_without_si_changes_nothing_and_keeps_no_copy(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    code, _ = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "no"
    )

    assert code == 1
    assert [s.id for s in await _sources(owner)] == [old.id]
    assert [p.name for p in _kept_files()] == [
        f"{hashlib.sha256(_OLD_BODY.encode()).hexdigest()}.md"
    ]


async def test_replace_without_the_pin_changes_nothing_and_audits_the_refusal(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    code, lines = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "SI", pin="000000"
    )

    assert code == 1
    assert [s.id for s in await _sources(owner)] == [old.id]
    assert ("change", "document", None, "refused", "pin") in await _audit()
    assert not any("zznuevoz" in line for line in lines)


async def test_replace_of_an_unknown_document_changes_nothing(owner: int, tmp_path: Path) -> None:
    code, lines = await _run(
        _replace(999, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "SI"
    )

    assert code == 1
    assert "No hay un documento con ese id." in lines
    assert await _sources(owner) == []
    assert _kept_files() == []


async def test_replace_with_a_file_already_stored_is_refused_as_the_duplicate_it_is(
    owner: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _stored_old(owner, tmp_path)
    same = _file(tmp_path, "igual.md", _OLD_BODY)  # the very bytes of the old document

    def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("read again")

    monkeypatch.setattr(admin_docs, "extract_text", never)
    code, lines = await _run(_replace(old.id, same), "sin fecha", "SI")

    assert code == 1
    assert "Ese archivo ya está guardado como documento." in lines
    assert [s.id for s in await _sources(owner)] == [old.id]
    assert ("change", "document", None, "refused", "exists") in await _audit()
    assert [p.name for p in _kept_files()] == [
        f"{hashlib.sha256(_OLD_BODY.encode()).hexdigest()}.md"
    ]


async def test_replace_audits_the_ids_of_both_documents_and_never_a_title_or_a_text(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    code, _ = await _run(
        _replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "SI"
    )

    assert code == 0
    (new,) = await _sources(owner)
    audit = await _audit()
    assert audit[:2] == [  # newest first
        ("delete", "document", str(old.id), "applied", f"replaced_by:{new.id}"),
        ("add", "document", str(new.id), "applied", f"replaces:{old.id}"),
    ]
    assert _TITLE not in json.dumps(audit)
    assert "zznuevoz" not in json.dumps(audit)


async def test_replace_registers_the_old_source_and_its_line_replays_idempotently(
    owner: int, tmp_path: Path
) -> None:
    old = await _stored_old(owner, tmp_path)

    assert (
        await _run(_replace(old.id, _file(tmp_path, "nuevo.md", _NEW_BODY)), "sin fecha", "SI")
    )[0] == 0

    register = deletion_register.register_path().read_text(encoding="utf-8").splitlines()
    assert [(json.loads(line)["kind"], json.loads(line)["id"]) for line in register] == [
        ("document", old.id)
    ]
    await db.open_db()
    try:
        assert await deletion_register.replay_register() == 0
    finally:
        await db.close_db()


async def test_remove_deletes_the_original_of_the_document_too(owner: int, manual: Path) -> None:
    await _run(_add(manual), "SI")
    (source,) = await _sources(owner)
    assert len(_kept_files()) == 1

    code, _ = await _run(AdminRequest(command="docs", action="remove", row_id=source.id), "SI")

    assert code == 0
    assert _kept_files() == []
    assert manual.read_bytes() == _BODY.encode()  # the owner's own file is never the original


def test_the_parser_reads_docs_replace_with_its_id_and_its_file() -> None:
    args = admin_cli._parser().parse_args(["docs", "replace", "7", "nuevo.md", "--dry-run"])
    request = admin_cli._request(args)

    assert (request.command, request.action, request.row_id, request.dry_run) == (
        "docs",
        "replace",
        7,
        True,
    )
    assert request.file is not None
    assert request.file.name == "nuevo.md"
    assert not admin_cli._runs_with_server(request)  # the server must be stopped


# --- the fix round of Task 9: stale claims at the CLI, the copy owed before it exists -----------


async def _insert_claimed_job(replaces: int) -> int:
    """An approved job a crash left claimed, replacing *replaces* (other bytes, other file)."""
    sha = hashlib.sha256(b"bytes canarios de un job con claim").hexdigest()
    await db.open_db()
    try:
        async with db.transaction() as conn:
            cursor = await conn.execute(
                "INSERT INTO document_jobs (file_sha256, file_name, format, lane, suggested_level, "
                "state, storing, replaces_source_id, title, level, created_at, updated_at) "
                "VALUES (?, 'canario.txt', 'txt', 'light', 'normal', 'approved', 1, ?, "
                "'Informe canario', 'normal', ?, ?)",
                (sha, replaces, _NOW, _NOW),
            )
            job_id = int(cursor.lastrowid or 0)
            await cursor.close()
        return job_id
    finally:
        await db.close_db()


async def _job_state(job_id: int) -> tuple[object, ...]:
    await db.open_db()
    try:
        cursor = await db.get_conn().execute(
            "SELECT state, storing FROM document_jobs WHERE id = ?", (job_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
    finally:
        await db.close_db()
    assert row is not None
    return tuple(row)


async def test_a_claim_a_crash_left_does_not_shield_its_job_from_the_owners_remove(
    owner: int, manual: Path
) -> None:
    """The server is off, so no claim is alive: the CLI clears it after the replay."""
    await _run(_add(manual), "SI")
    (source,) = await _sources(owner)
    job = await _insert_claimed_job(source.id)

    code, _ = await _run(AdminRequest(command="docs", action="remove", row_id=source.id), "SI")

    assert code == 0
    assert await _sources(owner) == []
    assert await _job_state(job) == ("cancelled", 0)  # not left to store the forgotten document


async def test_an_unrelated_waiting_line_does_not_keep_a_stale_claim_alive(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line a role key holds back is no reason to keep a crash's claim: the remove still wins."""
    await _run(_add(manual), "SI")
    (source,) = await _sources(owner)
    job = await _insert_claimed_job(source.id)

    async def one_waits() -> int:
        return 1

    monkeypatch.setattr(admin_cli, "waiting_deletions", one_waits)
    code, lines = await _run(AdminRequest(command="docs", action="remove", row_id=source.id), "SI")

    assert code == 0
    assert any("esperan" in line for line in lines)  # the warning is kept
    assert await _sources(owner) == []
    assert await _job_state(job) == ("cancelled", 0)  # not left to store the forgotten document


async def test_docs_add_owes_the_hash_before_the_copy_and_the_store_settles_it(
    owner: int, manual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = hashlib.sha256(_BODY.encode()).hexdigest()
    seen: list[list[str]] = []
    real = admin_docs._keep_copy

    async def spy(
        path: Path,
        file_sha256: str,
        request: admin_docs.DocsRequest,
        now: str,
        write_text: Callable[[str], None],
    ) -> object:
        seen.append(await document_originals_owed.owed_hashes())
        return await real(path, file_sha256, request, now, write_text)

    monkeypatch.setattr(admin_docs, "_keep_copy", spy)

    code, _ = await _run(_add(manual), "SI")

    assert code == 0
    assert seen == [[sha]]  # owed while the copy is made
    await db.open_db()
    try:
        assert await document_originals_owed.owed_hashes() == []  # stored: no longer owed
    finally:
        await db.close_db()


async def test_a_copy_a_crash_left_without_a_source_is_swept_at_the_next_start(
    owner: int,
) -> None:
    """A cut between the copy and the store: the hash was owed first, so the copy is found."""
    data = b"copia huerfana canaria"
    sha = hashlib.sha256(data).hexdigest()
    source_file = settings.documents_dir.parent / "huerfano.txt"
    source_file.write_bytes(data)
    await db.open_db()
    try:
        await document_originals_owed.owe(sha)
        await asyncio.to_thread(
            document_originals.copy_original, settings.documents_dir, source_file, sha
        )
        orphan = settings.documents_dir / "originals" / f"{sha}.txt"
        assert orphan.is_file()

        await deletion_register.replay_register()  # the next start

        assert not orphan.exists()
        assert await document_originals_owed.owed_hashes() == []
    finally:
        await db.close_db()
