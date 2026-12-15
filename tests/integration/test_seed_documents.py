"""The alta's documents: `documents/manifest.toml` beside the seed file (Plan 0088 Task B4, D-16).

The dry run lists each document with its sections and level; the owner's ``SI`` applies them in
the commissioning's one transaction; a missing file or an unknown level refuses the whole load;
``--replace`` replaces only the documents the alta loaded, and only while commissioning. Canary
files only.
"""

from __future__ import annotations

import hashlib
import sys
from typing import TYPE_CHECKING

import pytest
from server.memory import document_extract, document_store
from server.memory.commissioning import close_commissioning, get_open_commissioning
from server.memory.document_store import NewSection, NewSource
from server.settings import settings

from server import db
from tests.integration.seed_household import NOW
from tests.integration.test_seed_cli import (
    _command,
    _count,
    _details,
    _file,
    _Terminal,
    _with_db,
    prepared,
)
from tests.unit.seed_data import minimal_seed

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

pytestmark = pytest.mark.integration

__all__ = ["prepared"]  # the fixture, imported so this module can use it

_MANUAL = "# Manual\n\nzzfiltro: gírelo a la izquierda.\n\n## Tambor\n\nzztambor limpio.\n"
_RECIPE = "zzlevadura tibia.\n\nzzhorno a doscientos grados.\n"


def _alta(tmp_path: Path, manifest: str, files: dict[str, str]) -> Path:
    """A seed file with a `documents/` folder beside it."""
    seed = _file(tmp_path / "alta", minimal_seed())
    folder = seed.parent / "documents"
    folder.mkdir()
    (folder / "manifest.toml").write_bytes(manifest.encode())
    for name, text in files.items():
        (folder / name).write_bytes(text.encode())
    return seed


_TWO = """
[[document]]
file = "manual.md"
title = "Manual zzcanario"
level = "sensitive"

[[document]]
file = "receta.txt"
title = "Receta zzcanaria"
"""


async def _sources() -> list[tuple[str, str, str]]:
    async def read() -> list[tuple[str, str, str]]:
        cursor = await db.get_conn().execute(
            "SELECT title, level, channel FROM document_sources ORDER BY id"
        )
        rows = [(str(r[0]), str(r[1]), str(r[2])) for r in await cursor.fetchall()]
        await cursor.close()
        return rows

    return await _with_db(read)


async def test_the_dry_run_lists_the_documents_and_writes_nothing(
    prepared: Path, tmp_path: Path
) -> None:
    seed = _alta(tmp_path, _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})
    terminal = _Terminal()

    assert await _command(seed, terminal) == 0

    assert "Manual zzcanario: md, sensitive, 2 secciones" in terminal.text
    assert "Receta zzcanaria: txt, normal, 2 secciones" in terminal.text
    assert await _count("document_sources") == 0


async def test_the_apply_stores_them_in_the_commissioning_transaction(
    prepared: Path, tmp_path: Path
) -> None:
    seed = _alta(tmp_path, _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})

    code = await _command(seed, _Terminal("SI"), apply=True, commissioning=_details())

    assert code == 0
    assert await _sources() == [
        ("Manual zzcanario", "sensitive", "import_file"),
        ("Receta zzcanaria", "normal", "import_file"),
    ]
    assert await _count("document_sections") == 4
    assert await _with_db(get_open_commissioning) is not None


@pytest.mark.parametrize(
    "manifest, files",
    [
        ('[[document]]\nfile = "falta.md"\ntitle = "Falta"\n', {}),
        (
            '[[document]]\nfile = "manual.md"\ntitle = "Manual"\nlevel = "secret"\n',
            {"manual.md": _MANUAL},
        ),
        ('[[document]]\nfile = "wifi.txt"\ntitle = "Wifi"\n', {"wifi.txt": "clave: zorro4821"}),
        (  # a secret only the whole text shows: no section and no boundary window holds it
            '[[document]]\nfile = "wifi.txt"\ntitle = "Wifi"\n',
            {"wifi.txt": "zzreceta.\n\nla clave\n\ndel\n\nwifi es Zorro4821\n\nzzhorno."},
        ),
        ('[[document]]\nfile = "../fuera.md"\ntitle = "Fuera"\n', {}),
    ],
)
async def test_a_bad_document_refuses_the_whole_load(
    prepared: Path, tmp_path: Path, manifest: str, files: dict[str, str]
) -> None:
    seed = _alta(tmp_path, manifest, files)
    (tmp_path / "alta" / "fuera.md").write_bytes(_MANUAL.encode())
    terminal = _Terminal("SI")

    assert await _command(seed, terminal, apply=True, commissioning=_details()) == 1

    assert await _count("document_sources") == 0
    assert await _with_db(get_open_commissioning) is None
    assert "document" in terminal.text


async def _admin_document(owner_title: str) -> None:
    async def insert() -> None:
        cursor = await db.get_conn().execute("SELECT MIN(id) FROM entities WHERE type = 'person'")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None
        source = NewSource(
            owner_entity_id=int(row[0]),
            title=owner_title,
            file_sha256="f" * 64,
            format="md",
            level="normal",
            channel="admin_local",
            loaded_at=NOW,
            loaded_by_entity_id=None,
        )
        async with db.transaction() as conn:
            await document_store.insert_source(
                conn, source=source, sections=[NewSection(0, "", "zzadmin")]
            )

    await _with_db(insert)


async def test_replace_swaps_only_the_alta_documents(prepared: Path, tmp_path: Path) -> None:
    first = _alta(tmp_path / "uno", _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})
    assert await _command(first, _Terminal("SI"), apply=True, commissioning=_details()) == 0
    await _admin_document("Nota zzadmin")
    second = _alta(
        tmp_path / "dos",
        '[[document]]\nfile = "receta.txt"\ntitle = "Receta nueva"\n',
        {"receta.txt": _RECIPE + "\nzzotra linea.\n"},
    )

    assert await _command(second, _Terminal("SI"), apply=True, replace=True) == 0

    assert await _sources() == [
        ("Nota zzadmin", "normal", "admin_local"),
        ("Receta nueva", "normal", "import_file"),
    ]


async def test_replace_is_refused_after_the_commissioning_closed(
    prepared: Path, tmp_path: Path
) -> None:
    seed = _alta(tmp_path, _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})
    assert await _command(seed, _Terminal("SI"), apply=True, commissioning=_details()) == 0

    async def close() -> None:
        record = await get_open_commissioning()
        assert record is not None
        await close_commissioning(record.id, NOW)

    await _with_db(close)

    assert await _command(seed, _Terminal("SI"), apply=True, replace=True) == 1
    assert len(await _sources()) == 2


async def test_a_second_load_keeps_the_stored_documents_as_unchanged(
    prepared: Path, tmp_path: Path
) -> None:
    """Review: re-running the alta with the same manifest must not refuse the whole load."""
    seed = _alta(tmp_path, _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})
    assert await _command(seed, _Terminal("SI"), apply=True, commissioning=_details()) == 0
    terminal = _Terminal("SI")

    assert await _command(seed, terminal, apply=True) == 0

    assert len(await _sources()) == 2
    assert "ya guardado" in terminal.text


async def test_a_file_name_with_a_null_byte_is_refused_as_not_found(
    prepared: Path, tmp_path: Path
) -> None:
    seed = _alta(tmp_path, '[[document]]\nfile = "a\u0000b.md"\ntitle = "Nulo"\n', {})

    assert await _command(seed, _Terminal("SI"), apply=True, commissioning=_details()) == 1


_WORD_AND_PHOTO = """
[[document]]
file = "garantia.docx"
title = "Garantía zzcanaria"

[[document]]
file = "boleta.jpg"
title = "Boleta zzcanaria"
"""


async def test_the_alta_loads_a_word_file_and_a_photo(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 0091: the alta's folder takes the new formats through the same extraction.

    The Word file is read by the real child; the photo's child is a double (no OCR model in CI)
    that answers with the protocol of the real one, so only the reading itself is faked.
    """
    import docx  # noqa: PLC0415 - only this test builds a Word canary

    seed = _alta(tmp_path, _WORD_AND_PHOTO, {})
    folder = seed.parent / "documents"
    document = docx.Document()
    document.add_heading("Garantía zzcanaria", level=1)
    document.add_paragraph("zzfiltro cada seis meses.")
    document.save(str(folder / "garantia.docx"))
    (folder / "boleta.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
    real = document_extract._child_command

    def child(path: Path, stored: str, token: str) -> Sequence[str]:
        if stored != "image":
            return real(path, stored, token)
        script = (
            "import sys, json; "
            "sys.stdout.write(json.dumps([{'text': 'zzboleta total 9990', 'confidence': 0.9}]))"
        )
        return [sys.executable, "-c", script]

    monkeypatch.setattr(document_extract, "_child_command", child)
    terminal = _Terminal()

    assert await _command(seed, terminal) == 0

    assert "Garantía zzcanaria: docx, normal," in terminal.text
    assert "Boleta zzcanaria: image, normal," in terminal.text


async def test_the_alta_shows_a_long_reading_as_it_goes(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final review I3: a 750-page scan in the alta's folder must not sit silent for an hour."""
    seed = _alta(
        tmp_path,
        '[[document]]\nfile = "escaneado.pdf"\ntitle = "Escaneado zzcanario"\n',
        {"escaneado.pdf": "%PDF-1.7 zz"},
    )
    script = (
        "import sys, json\nT = sys.argv[1]\n"
        "for done in range(3):\n"
        "    sys.stderr.write(f'{T} progress {done} 2\\n'); sys.stderr.flush()\n"
        "sys.stdout.write(json.dumps([{'text': t, 'confidence': None}"
        " for t in ('zzpagina uno', 'zzpagina dos')]))\n"
    )

    def child(_path: Path, _stored: str, token: str) -> Sequence[str]:
        return [sys.executable, "-c", script, token]

    monkeypatch.setattr(document_extract, "_child_command", child)
    terminal = _Terminal()

    assert await _command(seed, terminal) == 0

    assert "Leyendo… página 2 de 2" in terminal.text


_FLAGGED = "zzreceta tibia.\n\nLa clave del wifi: zorro4821.\n\nzzhorno a doscientos grados.\n"


async def test_a_flagged_section_is_dropped_and_the_report_shows_before_si(
    prepared: Path, tmp_path: Path
) -> None:
    """Plan 0092 Task 11: the alta drops the section with a code, not the document, and says so."""
    seed = _alta(
        tmp_path,
        '[[document]]\nfile = "receta.txt"\ntitle = "Receta zzcanaria"\n',
        {"receta.txt": _FLAGGED},
    )
    dry = _Terminal()

    assert await _command(seed, dry) == 0  # a dry run asks nothing: the report is shown before SI

    assert "Receta zzcanaria: txt, normal, 2 secciones" in dry.text
    assert any(
        line.strip() == "Quité 1 sección porque tenía una clave o un código." for line in dry.lines
    )
    assert "Líneas repetidas quitadas: 0." in dry.text
    assert any(line.strip().startswith("Lectura: ") for line in dry.lines)
    assert "zorro4821" not in dry.text
    assert await _count("document_sections") == 0

    applied = _Terminal("SI")
    assert await _command(seed, applied, apply=True, commissioning=_details()) == 0
    assert await _count("document_sections") == 2


async def test_the_report_counts_the_pages_of_a_scan(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = _alta(
        tmp_path,
        '[[document]]\nfile = "escaneado.pdf"\ntitle = "Escaneado zzcanario"\n',
        {"escaneado.pdf": "%PDF-1.7 zz"},
    )
    script = (
        "import sys, json\n"
        "pages = [('zzpagina uno', None), ('zzpagina dos', 0.30), ('zzpagina tres', 1.0), ('', None)]\n"
        "sys.stdout.write(json.dumps([{'text': t, 'confidence': c} for t, c in pages]))\n"
    )

    def child(_path: Path, _stored: str, _token: str) -> Sequence[str]:
        return [sys.executable, "-c", script]

    monkeypatch.setattr(document_extract, "_child_command", child)
    terminal = _Terminal()

    assert await _command(seed, terminal) == 0

    assert "Páginas: 1 con texto, 2 leídas por OCR, 1 vacía, 1 dudosa." in terminal.text


def _brain_bytes() -> bytes:
    path = settings.brain_db_path
    return b"".join(p.read_bytes() for p in path.parent.glob(path.name + "*") if p.is_file())


async def test_replace_takes_the_original_and_the_wal_bytes_of_the_documents_it_retracts(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alta's ``--replace`` deletes outside the register: its caller finishes the job."""
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "documentos")
    first = _alta(tmp_path / "uno", _TWO, {"manual.md": _MANUAL, "receta.txt": _RECIPE})
    assert await _command(first, _Terminal("SI"), apply=True, commissioning=_details()) == 0
    kept = tmp_path / "documentos" / "originals"
    kept.mkdir(parents=True)
    manual_original = kept / f"{hashlib.sha256(_MANUAL.encode()).hexdigest()}.md"
    manual_original.write_bytes(_MANUAL.encode())  # what a ``docs add`` of the same file kept
    assert b"zzfiltro" in _brain_bytes()
    second = _alta(
        tmp_path / "dos",
        '[[document]]\nfile = "receta.txt"\ntitle = "Receta nueva"\n',
        {"receta.txt": _RECIPE + "\nzzotra linea.\n"},
    )

    assert await _command(second, _Terminal("SI"), apply=True, replace=True) == 0

    assert not manual_original.exists()
    assert b"zzfiltro" not in _brain_bytes()  # not in the database file, not in its log
