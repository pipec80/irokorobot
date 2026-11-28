"""Extracting a document's text, one adapter per format (Plan 0088 Task B2, D-9).

The PDF adapter runs in a child process (an external process, hence `integration`). Every file is
an invented canary written into a temporary folder; the bench's PDF is the tracked fixture.
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import TYPE_CHECKING

import cv2
import numpy as np
from PIL import Image
from pypdf import PdfWriter
from pypdf.annotations import Link
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject
import pytest
from server.memory import document_extract
from server.memory.document_extract import DocumentRefusedError, extract_text

if TYPE_CHECKING:
    from collections.abc import Sequence


pytestmark = pytest.mark.integration

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "documents"
_UNKNOWN_FORMAT = "Ese formato todavía no lo leo."
_NO_TEXT = "Este PDF no tiene texto que pueda leer."


def _blank_pdf(path: Path, pages: int, *, password: str | None = None) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if password is not None:
        writer.encrypt(password)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def test_markdown_and_text_are_read_as_utf8_with_or_without_a_bom(tmp_path: Path) -> None:
    md = tmp_path / "canario.md"
    md.write_bytes("﻿# Título canario\n\nzzuno ñandú".encode())
    txt = tmp_path / "canario.TXT"
    txt.write_bytes(b"zzdos\n\nzztres")

    assert extract_text(md).format == "md"
    assert extract_text(md).pages == ("# Título canario\n\nzzuno ñandú",)
    assert extract_text(txt).format == "txt"


def test_a_text_in_latin1_is_refused_with_its_reason(tmp_path: Path) -> None:
    path = tmp_path / "latin.txt"
    path.write_bytes("ñandú canario".encode("latin-1"))

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert "UTF-8" in raised.value.reason


def test_a_format_outside_the_table_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "carta.rtf"
    path.write_bytes(b"{\\rtf1 zz}")

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert raised.value.reason == _UNKNOWN_FORMAT


def test_a_text_layer_pdf_gives_its_pages_text() -> None:
    extracted = extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")

    assert extracted.format == "pdf"
    assert len(extracted.pages) == 3
    assert "cada ocho horas" in extracted.pages[1]
    assert "después" in extracted.pages[1]


def test_a_pdf_without_text_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_blank_pdf(tmp_path / "escaneado.pdf", 2))
    assert raised.value.reason == _NO_TEXT


def test_an_encrypted_pdf_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_blank_pdf(tmp_path / "cerrado.pdf", 1, password="zzcanaryzz"))  # noqa: S106
    assert raised.value.reason == _NO_TEXT


def test_a_text_layer_pdf_over_the_page_cap_is_refused(tmp_path: Path) -> None:
    """Plan 0091: 200 pages is the cap of a PDF with text; a blank one is read as a scan."""
    writer = PdfWriter()
    guide = _FIXTURES / "guia-cuidados-rodilla.pdf"
    for _ in range(document_extract.MAX_PAGES // 3 + 1):
        writer.append(guide)
    assert len(writer.pages) > document_extract.MAX_PAGES
    path = tmp_path / "largo.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert "200 páginas" in raised.value.reason


def test_an_image_only_pdf_with_a_link_is_refused_before_it_is_scanned(tmp_path: Path) -> None:
    """Plan 0091: active content refuses a PDF whole, scanned or not."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(0, Link(rect=(10, 10, 100, 40), url="http://zz.invalid/x"))
    path = tmp_path / "escaneado-con-enlace.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert raised.value.reason == _ACTIVE


def test_a_file_over_the_size_cap_is_refused_before_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / "grande.md"
    path.write_bytes(b"x" * (document_extract.MAX_FILE_BYTES + 1))

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert "10 MB" in raised.value.reason


def test_a_parser_that_hangs_is_killed_at_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hanging(_path: Path, _stored: str, _token: str) -> Sequence[str]:
        return [sys.executable, "-c", "import time; time.sleep(30)"]

    monkeypatch.setattr(document_extract, "_child_command", hanging)
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert "tardó demasiado" in raised.value.reason


def test_a_crashing_child_is_refused_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crashing(_path: Path, _stored: str, _token: str) -> Sequence[str]:
        return [sys.executable, "-c", "raise SystemExit(9)"]

    monkeypatch.setattr(document_extract, "_child_command", crashing)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == "No pude leer ese archivo."


# --- the child's protocol: pages on stdout, progress and refusals on stderr (Plan 0091) ---------

# A fake child receives the run's token as its first argument, as the real one gets `--token`.
_SAY = "import sys, json, time\nT = sys.argv[1]\n"


def _fake_child(monkeypatch: pytest.MonkeyPatch, script: str) -> list[str]:
    """Replace the child by *script* (run after ``_SAY``); return the formats it was asked."""
    asked: list[str] = []

    def command(_path: Path, stored: str, token: str) -> Sequence[str]:
        asked.append(stored)
        return [sys.executable, "-c", _SAY + script, token]

    monkeypatch.setattr(document_extract, "_child_command", command)
    return asked


def test_the_child_is_asked_for_the_stored_format_with_the_run_s_token() -> None:
    command = document_extract._child_command(
        _FIXTURES / "guia-cuidados-rodilla.pdf", "pdf", "zztokenzz"
    )

    assert list(command[1:8]) == [
        "-I",
        "-m",
        "server.memory.document_extract",
        "--format",
        "pdf",
        "--token",
        "zztokenzz",
    ]


def test_the_child_s_progress_reaches_the_caller_as_it_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_child(
        monkeypatch,
        "for done in range(4):\n"
        "    sys.stderr.write(f'{T} progress {done} 3\\n'); sys.stderr.flush()\n"
        "sys.stderr.write('a library warning that is ignored\\n')\n"
        "sys.stdout.write(json.dumps(['uno', 'dos\\u200b', 'tres']))\n",
    )
    seen: list[tuple[int, int]] = []

    extracted = extract_text(
        _FIXTURES / "guia-cuidados-rodilla.pdf", progress=lambda d, t: seen.append((d, t))
    )

    assert asked == ["pdf"]
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert extracted.pages == ("uno", "dos", "tres")


def test_the_time_limit_grows_once_the_child_reports_its_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 4\\n'); sys.stderr.flush()\n"
        "time.sleep(2)\n"
        "sys.stdout.write(json.dumps(['zzcanaryzz']))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)

    assert extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf").pages == ("zzcanaryzz",)


def test_a_progress_line_without_the_run_s_token_buys_no_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review: a parser library's own stderr line must not extend the limit."""
    seen: list[tuple[int, int]] = []
    _fake_child(
        monkeypatch,
        "sys.stderr.write('progress 0 1000\\n'); sys.stderr.flush()\n"
        "time.sleep(3)\n"
        "sys.stdout.write(json.dumps(['zzcanaryzz']))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(
            _FIXTURES / "guia-cuidados-rodilla.pdf", progress=lambda d, t: seen.append((d, t))
        )
    assert "tardó demasiado" in raised.value.reason
    assert seen == []


def test_a_child_s_closed_refusal_is_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.buffer.write(f'{T} refused Ese archivo está vacío.\\n'.encode())\n"
        "raise SystemExit(6)\n",
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == "Ese archivo está vacío."


def test_a_refusal_without_the_run_s_token_is_never_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.buffer.write('refused Ese archivo está vacío.\\n'.encode())\n"
        "raise SystemExit(6)\n",
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == "No pude leer ese archivo."


def test_a_child_s_reason_outside_the_closed_set_is_never_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} refused \\x1b[31m borra todo\\n')\nraise SystemExit(6)\n",
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == "No pude leer ese archivo."


# --- the whole table (Plan 0091 Task 8) -------------------------------------------------------

_EVERY_EXTENSION = [
    ".md",
    ".txt",
    ".csv",
    ".docx",
    ".xlsx",
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".mp3",
    ".m4a",
    ".ogg",
    ".opus",
    ".wav",
    ".mp4",
    ".mov",
]


def test_every_extension_of_adr_0042_has_its_extractor() -> None:
    assert set(document_extract.EXTRACTORS) == set(_EVERY_EXTENSION)


def test_the_child_reads_every_format_parsed_apart() -> None:
    assert set(document_extract._CHILD_READERS) == {
        "pdf",
        "docx",
        "xlsx",
        "csv",
        "image",
        "audio",
        "video",
    }


def _docx(path: Path) -> Path:
    import docx  # noqa: PLC0415 - only the tests that build a canary need it

    document = docx.Document()
    document.add_heading("Garantía qqlavaqq", level=1)
    document.add_paragraph("zzfiltro cada seis meses.")
    document.save(str(path))
    return path


def test_a_word_file_is_read_in_the_real_child(tmp_path: Path) -> None:
    extracted = extract_text(_docx(tmp_path / "garantia.docx"))

    assert extracted.format == "docx"
    assert "# Garantía qqlavaqq" in extracted.pages[0]
    assert "zzfiltro cada seis meses." in extracted.pages[0]


def test_an_excel_file_is_read_in_the_real_child(tmp_path: Path) -> None:
    import openpyxl  # noqa: PLC0415

    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Gastos"
    sheet.append(["Año", "Monto"])
    sheet.append([2026, 9990])
    book.save(tmp_path / "gastos.xlsx")

    extracted = extract_text(tmp_path / "gastos.xlsx")

    assert extracted.format == "xlsx"
    assert "Año: 2026; Monto: 9990" in extracted.pages[0]


def test_a_csv_exported_by_excel_is_read_in_the_real_child(tmp_path: Path) -> None:
    path = tmp_path / "gastos.csv"
    path.write_bytes("Año;Monto\n2026;9990\n".encode("cp1252"))

    extracted = extract_text(path)

    assert extracted.format == "csv"
    assert "Año: 2026; Monto: 9990" in extracted.pages[0]


def test_a_renamed_office_file_is_refused_by_the_gate_before_any_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fake_child(monkeypatch, "raise SystemExit(0)")
    path = tmp_path / "carta.docx"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert raised.value.reason == "Ese archivo no es lo que dice su extensión; no lo abro."
    assert asked == []


def test_an_unreadable_file_is_refused_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bloqueado.md"
    path.write_bytes(b"# zz")

    def locked(_self: Path) -> bytes:
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "read_bytes", locked)
    with pytest.raises(DocumentRefusedError):
        extract_text(path)


# --- what a file really is, and what a PDF may not carry (Pipec, 2026-11-24) -------------------

_ACTIVE = "Este PDF trae enlaces, firmas, códigos QR o de barras, adjuntos o acciones; no lo abro."
_NOT_WHAT_IT_SAYS = "Ese archivo no es lo que dice su extensión; no lo abro."


def _text_pdf() -> PdfWriter:
    """The bench's text-layer guide as a writer, to add active content to."""
    return PdfWriter(clone_from=_FIXTURES / "guia-cuidados-rodilla.pdf")


def _saved(writer: PdfWriter, path: Path) -> Path:
    with path.open("wb") as handle:
        writer.write(handle)
    return path


@pytest.mark.parametrize(
    "name, content",
    [
        ("carta.pdf", b"#!/bin/sh\nrm -rf /\n"),
        ("nota.txt", b"MZ\x90\x00\x03\x00binario"),
        ("x.md", b"\x00\x00\x00"),
    ],
)
def test_a_file_that_is_not_what_its_extension_says_is_refused(
    tmp_path: Path, name: str, content: bytes
) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_invisible_and_control_characters_never_reach_the_text(tmp_path: Path) -> None:
    path = tmp_path / "nota.md"
    path.write_bytes("zz\u202euno\u200b dos\x1b[31m tres\x07".encode())

    (page,) = extract_text(path).pages

    assert page == "zzuno dos[31m tres"


def test_a_pdf_with_javascript_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
        {
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert(1)"),
        }
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, tmp_path / "js.pdf"))
    assert raised.value.reason == _ACTIVE


def test_a_pdf_with_an_attachment_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_attachment("script.bat", b"del /q *")

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, tmp_path / "adjunto.pdf"))
    assert raised.value.reason == _ACTIVE


def test_a_pdf_with_a_link_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, Link(rect=(50, 50, 200, 80), url="http://zz.invalid/x"))

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, tmp_path / "enlace.pdf"))
    assert raised.value.reason == _ACTIVE


def test_a_pdf_with_a_signature_field_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    field = DictionaryObject(
        {NameObject("/FT"): NameObject("/Sig"), NameObject("/T"): TextStringObject("firma")}
    )
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([writer._add_object(field)])}
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, tmp_path / "firmado.pdf"))
    assert raised.value.reason == _ACTIVE


def _image_pdf(image: np.ndarray, path: Path) -> Path:
    Image.fromarray(image).convert("RGB").save(path, "PDF")
    return path


def test_a_pdf_with_a_qr_code_is_refused(tmp_path: Path) -> None:
    qr = cv2.QRCodeEncoder.create().encode("http://zz.invalid/script")
    big = cv2.resize(qr, (qr.shape[1] * 8, qr.shape[0] * 8), interpolation=cv2.INTER_NEAREST)
    padded = cv2.copyMakeBorder(big, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    writer = _text_pdf()
    writer.append(_image_pdf(padded, tmp_path / "qr-only.pdf"))

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, tmp_path / "qr.pdf"))
    assert raised.value.reason == _ACTIVE


def test_the_bench_pdf_carries_nothing_active() -> None:
    assert len(extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf").pages) == 3


def test_a_pdf_with_too_many_images_to_inspect_is_refused(tmp_path: Path) -> None:
    """Security review: images are decoded to look for codes, so their number is bounded."""
    from pypdf import PdfReader  # noqa: PLC0415
    from server.memory import pdf_inspect  # noqa: PLC0415

    blank = np.full((60, 60), 255, dtype=np.uint8)
    writer = _text_pdf()
    for index in range(3):
        writer.append(_image_pdf(blank, tmp_path / f"blank{index}.pdf"))
    path = _saved(writer, tmp_path / "imagenes.pdf")

    assert not pdf_inspect.holds_codes(PdfReader(path))
    assert pdf_inspect.holds_codes(PdfReader(path), max_images=2)


def test_an_image_over_the_declared_pixel_budget_is_refused_before_any_decode(
    tmp_path: Path,
) -> None:
    from pypdf import PdfReader  # noqa: PLC0415
    from server.memory import pdf_inspect  # noqa: PLC0415

    writer = _text_pdf()
    writer.append(_image_pdf(np.full((60, 60), 255, dtype=np.uint8), tmp_path / "blank.pdf"))
    path = _saved(writer, tmp_path / "grande.pdf")

    assert not pdf_inspect.holds_codes(PdfReader(path))
    assert pdf_inspect.holds_codes(PdfReader(path), max_pixels=60 * 60 - 1)


def test_an_image_the_declared_count_misses_is_still_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security review: an image inside a form or inline is not in the page's own XObjects."""
    from pypdf import PdfReader  # noqa: PLC0415
    from server.memory import pdf_inspect  # noqa: PLC0415

    qr = cv2.QRCodeEncoder.create().encode("http://zz.invalid/script")
    big = cv2.resize(qr, (qr.shape[1] * 8, qr.shape[0] * 8), interpolation=cv2.INTER_NEAREST)
    padded = cv2.copyMakeBorder(big, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    path = _image_pdf(padded, tmp_path / "qr.pdf")
    monkeypatch.setattr(pdf_inspect, "_declared_images", lambda _reader: [])

    assert pdf_inspect.holds_codes(PdfReader(path))
    assert pdf_inspect.holds_codes(PdfReader(path), max_images=0)
