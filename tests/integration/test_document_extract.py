"""Extracting a document's text, one adapter per format (Plan 0088 Task B2, D-9).

The PDF adapter runs in a child process (an external process, hence `integration`). Every file is
an invented canary written into a temporary folder; the bench's PDF is the tracked fixture.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import cv2
import numpy as np
from PIL import Image
from pydantic import ValidationError
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NullObject,
    PdfObject,
    RectangleObject,
    TextStringObject,
)
import pypdfium2 as pdfium
import pytest
from server.memory import document_extract, document_scanned
from server.memory.document_extract import DocumentRefusedError, extract_text
from server.settings import Settings, settings

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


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


def test_every_pdf_over_one_thousand_pages_is_refused(tmp_path: Path) -> None:
    """Plan 0092 (ADR 0043 decision 1): 1,000 pages is the cap of every PDF, typed or scanned."""
    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_blank_pdf(tmp_path / "largo.pdf", 1001))
    assert raised.value.reason == "Ese PDF pasa de 1.000 páginas; no lo leo."


def test_an_image_only_pdf_with_a_link_is_refused_before_it_is_scanned(tmp_path: Path) -> None:
    """Plan 0091: active content refuses a PDF whole, scanned or not."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(0, _link_doing(_action("/Launch")))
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
    monkeypatch.setattr(settings, "document_unit_stall_s", 1.0)  # a PDF has no total limit
    monkeypatch.setattr(settings, "document_child_start_s", 0.01)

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
# ``P(*texts)`` is the pages as the child writes them: ``{"text", "confidence"}`` objects.
_SAY = (
    "import sys, json, time\nT = sys.argv[1]\n"
    "P = lambda *texts: json.dumps([{'text': t, 'confidence': None} for t in texts])\n"
)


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
        "sys.stdout.write(P('uno', 'dos\\u200b', 'tres'))\n",
    )
    seen: list[tuple[int, int]] = []

    extracted = extract_text(
        _FIXTURES / "guia-cuidados-rodilla.pdf", progress=lambda d, t: seen.append((d, t))
    )

    assert asked == ["pdf"]
    assert seen == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert extracted.pages == ("uno", "dos", "tres")


def test_a_pdf_is_not_bound_by_the_total_limit_once_the_child_reports_its_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 4\\n'); sys.stderr.flush()\n"
        "time.sleep(2)\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(settings, "document_unit_stall_s", 3.0)

    assert extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf").pages == ("zzcanaryzz",)


def test_a_slow_start_is_not_a_stall_until_the_first_page_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 0093 Task 14d: the child's start-up and load fall in the allowance, not the stall."""
    _fake_child(
        monkeypatch,
        "time.sleep(2)\n"  # longer than the stall below: the interpreter and the OCR loading
        "sys.stderr.write(f'{T} progress 0 1\\n'); sys.stderr.flush()\n"
        "sys.stderr.write(f'{T} progress 1 1\\n'); sys.stderr.flush()\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    monkeypatch.setattr(settings, "document_unit_stall_s", 1.0)
    monkeypatch.setattr(settings, "document_child_start_s", 30.0)

    assert extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf").pages == ("zzcanaryzz",)


def test_a_silence_after_the_first_page_is_a_stall_whatever_the_start_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 1 4\\n'); sys.stderr.flush()\ntime.sleep(8)\n",
    )
    monkeypatch.setattr(settings, "document_unit_stall_s", 1.0)
    monkeypatch.setattr(settings, "document_child_start_s", 60.0)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert "tardó demasiado" in raised.value.reason


def test_a_progress_line_without_the_run_s_token_buys_no_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review: a parser library's own stderr line must not extend the limit."""
    seen: list[tuple[int, int]] = []
    _fake_child(
        monkeypatch,
        "sys.stderr.write('progress 0 1000\\n'); sys.stderr.flush()\n"
        "time.sleep(3)\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(settings, "document_unit_stall_s", 1.0)
    monkeypatch.setattr(settings, "document_child_start_s", 0.01)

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


# --- the confidence of each page crosses the protocol, closed (Plan 0092 Task 7) ----------------


def test_each_page_s_confidence_reaches_the_caller_with_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stdout.write(json.dumps([\n"
        "    {'text': 'uno', 'confidence': 0.42},\n"
        "    {'text': 'dos\\u200b', 'confidence': None},\n"
        "    {'text': 'tres', 'confidence': 1},\n"
        "    {'text': 'cuatro', 'confidence': 0.0},\n"
        "]))\n",
    )

    extracted = extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")

    assert extracted.pages == ("uno", "dos", "tres", "cuatro")
    assert extracted.confidences == (0.42, None, 1, 0.0)


def test_a_text_layer_pdf_has_no_confidence_on_any_page() -> None:
    extracted = extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")

    assert extracted.confidences == (None, None, None)


_REFUSED_READING = "No pude leer ese archivo."
_MALFORMED = [
    ('["uno"]', "the old protocol, a bare list of texts"),
    ('[{"text": "uno"}]', "no confidence key"),
    ('[{"confidence": 0.5}]', "no text key"),
    ('[{"text": "uno", "confidence": null, "extra": 1}]', "a key outside the closed set"),
    ('[{"text": 1, "confidence": null}]', "a text that is not a string"),
    ('[["uno", 0.5]]', "an entry that is not an object"),
    ('{"text": "uno", "confidence": null}', "not a list"),
    ('[{"text": "uno", "confidence": 1.5}]', "over one"),
    ('[{"text": "uno", "confidence": -0.1}]', "under zero"),
    ('[{"text": "uno", "confidence": "0.9"}]', "a string"),
    ('[{"text": "uno", "confidence": true}]', "a boolean"),
    ('[{"text": "uno", "confidence": NaN}]', "not a number"),
    ('[{"text": "uno", "confidence": Infinity}]', "infinite"),
]


@pytest.mark.parametrize("payload, why", _MALFORMED, ids=[why for _p, why in _MALFORMED])
def test_a_malformed_page_from_the_child_is_refused_never_trusted(
    monkeypatch: pytest.MonkeyPatch, payload: str, why: str
) -> None:
    _fake_child(monkeypatch, f"sys.stdout.write({payload!r})\n")

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == _REFUSED_READING, why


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

_ACTIVE = "Este PDF trae enlaces, firmas, adjuntos o acciones; no lo abro."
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


# --- links that only point (Plan 0094, P-1, ADR 0042 decision 6) ------------------------------


def _action(kind: str | None, following: PdfObject | None = None) -> DictionaryObject:
    """An action dictionary of *kind* (``None`` leaves ``/S`` out), with an optional ``/Next``."""
    action = DictionaryObject({NameObject("/Type"): NameObject("/Action")})
    if kind is not None:
        action[NameObject("/S")] = NameObject(kind)
    if following is not None:
        action[NameObject("/Next")] = following
    return action


def _link_doing(action: PdfObject) -> Link:
    """A link annotation whose ``/A`` is *action*."""
    link = Link(rect=(50, 50, 200, 80), url="http://zz.invalid/x")
    link[NameObject("/A")] = action
    return link


def _with_open_action(writer: PdfWriter, action: PdfObject) -> PdfWriter:
    writer._root_object[NameObject("/OpenAction")] = action
    return writer


def _assert_read(writer: PdfWriter, path: Path) -> str:
    """Save *writer*, extract it and return its text, which must be the guide's."""
    text = "".join(extract_text(_saved(writer, path)).pages)
    assert "cada ocho horas" in text
    return text


def _assert_refused_as_active(writer: PdfWriter, path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_saved(writer, path))
    assert raised.value.reason == _ACTIVE


def test_a_pdf_with_a_url_link_is_read(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, Link(rect=(50, 50, 200, 80), url="http://zz.invalid/x"))

    _assert_read(writer, tmp_path / "enlace.pdf")


def test_the_link_target_is_never_in_the_text(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, Link(rect=(50, 50, 200, 80), url="http://zz.invalid/x"))

    assert "zz.invalid" not in _assert_read(writer, tmp_path / "enlace.pdf")


def test_a_pdf_with_an_internal_link_is_read(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, Link(rect=(50, 50, 200, 80), target_page_index=0))

    _assert_read(writer, tmp_path / "interno.pdf")


def test_a_pdf_with_a_go_to_link_action_is_read(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, _link_doing(_action("/GoTo")))

    _assert_read(writer, tmp_path / "ir-a.pdf")


def test_a_pdf_whose_open_action_is_a_destination_is_read(tmp_path: Path) -> None:
    writer = _text_pdf()
    page = writer.pages[0].indirect_reference
    assert page is not None
    _with_open_action(writer, ArrayObject([page, NameObject("/Fit")]))

    _assert_read(writer, tmp_path / "destino.pdf")


def test_a_pdf_whose_open_action_is_a_go_to_is_read(tmp_path: Path) -> None:
    writer = _with_open_action(_text_pdf(), _action("/GoTo"))

    _assert_read(writer, tmp_path / "abrir-ir-a.pdf")


@pytest.mark.parametrize("in_array", [False, True], ids=["indirect", "array"])
def test_a_link_whose_next_action_is_javascript_is_refused(tmp_path: Path, in_array: bool) -> None:
    writer = _text_pdf()
    script = writer._add_object(_action("/JavaScript"))
    following = ArrayObject([script]) if in_array else script
    writer.add_annotation(0, _link_doing(_action("/URI", following)))

    _assert_refused_as_active(writer, tmp_path / "cadena.pdf")


def test_a_cyclic_next_chain_is_refused_and_ends(tmp_path: Path) -> None:
    writer = _text_pdf()
    first = _action("/URI")
    first_ref = writer._add_object(first)
    first[NameObject("/Next")] = writer._add_object(_action("/URI", first_ref))
    writer.add_annotation(0, _link_doing(first_ref))

    _assert_refused_as_active(writer, tmp_path / "ciclo.pdf")


@pytest.mark.parametrize("kind", ["/URI", "/JavaScript"])
def test_an_open_action_that_is_not_a_destination_or_goto_is_refused(
    tmp_path: Path, kind: str
) -> None:
    writer = _with_open_action(_text_pdf(), _action(kind))

    _assert_refused_as_active(writer, tmp_path / "al-abrir.pdf")


def test_an_open_go_to_that_chains_to_a_url_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    _with_open_action(writer, _action("/GoTo", writer._add_object(_action("/URI"))))

    _assert_refused_as_active(writer, tmp_path / "al-abrir-cadena.pdf")


@pytest.mark.parametrize(
    "kind",
    [
        "/Launch",
        "/GoToR",
        "/GoToE",
        "/SubmitForm",
        "/ImportData",
        "/Named",
        "/ResetForm",
        "/Hide",
        "/Rendition",
        "/JavaScript",
        None,
    ],
)
def test_a_link_with_another_action_is_refused(tmp_path: Path, kind: str | None) -> None:
    writer = _text_pdf()
    writer.add_annotation(0, _link_doing(_action(kind)))

    _assert_refused_as_active(writer, tmp_path / "otra-accion.pdf")


@pytest.mark.parametrize("kind", ["/URI", "/Named"])
def test_an_action_on_an_annotation_that_is_not_a_link_is_refused(
    tmp_path: Path, kind: str
) -> None:
    writer = _text_pdf()
    button = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/Rect"): RectangleObject((50, 50, 200, 80)),
            NameObject("/A"): _action(kind),
        }
    )
    writer.add_annotation(0, button)

    _assert_refused_as_active(writer, tmp_path / "boton.pdf")


# --- every other slot a link can carry (Plan 0094 Task 1, review) ------------------------------


def test_a_link_whose_second_action_slot_is_javascript_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    link = _link_doing(_action("/URI"))
    link[NameObject("/PA")] = _action("/JavaScript")
    writer.add_annotation(0, link)

    _assert_refused_as_active(writer, tmp_path / "pa.pdf")


def test_an_annotation_with_an_associated_file_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    link = _link_doing(_action("/URI"))
    link[NameObject("/AF")] = ArrayObject()
    writer.add_annotation(0, link)

    _assert_refused_as_active(writer, tmp_path / "af-anotacion.pdf")


def test_a_page_with_an_associated_file_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    writer.pages[0][NameObject("/AF")] = ArrayObject()

    _assert_refused_as_active(writer, tmp_path / "af-pagina.pdf")


def _page_and_fit(writer: PdfWriter) -> list[PdfObject]:
    page = writer.pages[0].indirect_reference
    assert page is not None
    return [page, NameObject("/Fit")]


@pytest.mark.parametrize(
    "destination",
    [
        pytest.param(lambda _w: ArrayObject([_action("/JavaScript")]), id="action-direct"),
        pytest.param(
            lambda w: ArrayObject([w._add_object(_action("/JavaScript"))]), id="action-reference"
        ),
        pytest.param(
            lambda w: ArrayObject([*_page_and_fit(w), _action("/JavaScript")]), id="after-the-fit"
        ),
        pytest.param(lambda w: ArrayObject([ArrayObject(_page_and_fit(w))]), id="nested-array"),
        pytest.param(lambda _w: ArrayObject(), id="empty"),
    ],
)
def test_an_open_action_array_that_is_not_a_plain_destination_is_refused(
    tmp_path: Path, destination: Callable[[PdfWriter], ArrayObject]
) -> None:
    writer = _text_pdf()
    _with_open_action(writer, destination(writer))

    _assert_refused_as_active(writer, tmp_path / "destino-raro.pdf")


def test_a_go_to_whose_destination_is_an_action_is_refused(tmp_path: Path) -> None:
    go_to = _action("/GoTo")
    go_to[NameObject("/D")] = _action("/JavaScript")
    writer = _with_open_action(_text_pdf(), go_to)

    _assert_refused_as_active(writer, tmp_path / "ir-a-raro.pdf")


def _link_to(writer: PdfWriter, destination: PdfObject) -> None:
    """Add a link with a ``/Dest`` and no ``/A`` (set afterwards: pypdf rewrites it on adding)."""
    added = writer.add_annotation(0, _link_doing(_action("/URI")))
    del added["/A"]
    added[NameObject("/Dest")] = destination


def test_a_link_whose_destination_is_an_action_is_refused(tmp_path: Path) -> None:
    writer = _text_pdf()
    _link_to(writer, _action("/JavaScript"))

    _assert_refused_as_active(writer, tmp_path / "dest-raro.pdf")


@pytest.mark.parametrize(
    "destination",
    [TextStringObject("capitulo-canario"), NameObject("/capitulo-canario")],
    ids=["string", "name"],
)
def test_a_pdf_with_a_link_to_a_named_destination_is_read(
    tmp_path: Path, destination: PdfObject
) -> None:
    writer = _text_pdf()
    _link_to(writer, destination)

    _assert_read(writer, tmp_path / "dest-con-nombre.pdf")


def test_a_pdf_whose_open_destination_has_null_places_is_read(tmp_path: Path) -> None:
    writer = _text_pdf()
    page = writer.pages[0].indirect_reference
    assert page is not None
    place = [page, NameObject("/XYZ"), NullObject(), NullObject(), NullObject()]
    _with_open_action(writer, ArrayObject(place))

    _assert_read(writer, tmp_path / "destino-xyz.pdf")


def test_an_action_type_written_as_a_text_string_is_refused(tmp_path: Path) -> None:
    action = _action(None)
    action[NameObject("/S")] = TextStringObject("/URI")
    writer = _text_pdf()
    writer.add_annotation(0, _link_doing(action))

    _assert_refused_as_active(writer, tmp_path / "tipo-texto.pdf")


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


def _qr_picture() -> np.ndarray:
    qr = cv2.QRCodeEncoder.create().encode("http://zz.invalid/script")
    big = cv2.resize(qr, (qr.shape[1] * 8, qr.shape[0] * 8), interpolation=cv2.INTER_NEAREST)
    return cv2.copyMakeBorder(big, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)


def _bars_picture() -> np.ndarray:
    """Black bars of three widths on white, with quiet zones: a barcode, drawn by hand."""
    widths = [1, 2, 1, 3, 2, 1, 1, 2, 3, 1, 2, 2, 1, 3, 1, 2] * 4
    bars = np.full((120, 8 * sum(2 * w for w in widths) + 80), 255, dtype=np.uint8)
    x = 40
    for width in widths:
        bars[20:100, x : x + 8 * width] = 0
        x += 16 * width
    return bars


@pytest.mark.parametrize("picture", [_qr_picture, _bars_picture], ids=["qr", "barcode"])
def test_a_text_pdf_with_a_code_in_an_image_loads_and_its_pages_are_read(
    tmp_path: Path, picture: Callable[[], np.ndarray]
) -> None:
    """Plan 0092 D-9: a code is never decoded nor followed, and no longer refuses a PDF."""
    writer = _text_pdf()
    writer.pages[0].merge_page(PdfReader(_image_pdf(picture(), tmp_path / "imagen.pdf")).pages[0])
    assert len(PdfReader(_saved(writer, tmp_path / "con-codigo.pdf")).pages[0].images) == 1

    extracted = extract_text(tmp_path / "con-codigo.pdf")

    assert len(extracted.pages) == 3
    assert all(extracted.pages)
    assert "cada ocho horas" in extracted.pages[1]


def test_the_bench_pdf_carries_nothing_active() -> None:
    assert len(extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf").pages) == 3


# --- a deadline per unit, not a total time (Plan 0092 Task 5, ADR 0043 decision 4) ----------------

# A fake PDF or recording is only its first bytes: the child that reads it is the script.
_FAKE_FILES = {"pdf": b"%PDF-1.4 fake", "wav": b"RIFF\x00\x00\x00\x00WAVE fake"}


def _fake_file(tmp_path: Path, suffix: str) -> Path:
    path = tmp_path / f"falso.{suffix}"
    path.write_bytes(_FAKE_FILES.get(suffix, b"a,b\n1,2\n"))
    return path


def _stall_at(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(settings, "document_unit_stall_s", seconds)
    # The start allowance is its own rule (tests/unit/test_document_child_watch.py): here a child
    # that says nothing is killed at the stall, so the first window is not lengthened.
    monkeypatch.setattr(settings, "document_child_start_s", 0.01)


# The deadline per unit of these tests leaves room for a child's start-up on a busy machine; a
# unit is a tick of the fake child. The silent children sleep far past the deadline, so a missing
# kill shows as a slow test, not a hung one.
_STALL_S = 2.0
_TICK = "0.15"
_SILENT = "time.sleep(8)\n"
_KILLED_BY_S = 6.0


@pytest.mark.parametrize("suffix", ["pdf", "wav"])
def test_a_long_reading_that_reports_every_unit_in_time_is_never_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """Twenty units (3 s in all) pass a 2 s deadline per unit and a 1 s total limit."""
    _fake_child(
        monkeypatch,
        "for done in range(21):\n"
        "    sys.stderr.write(f'{T} progress {done} 20\\n'); sys.stderr.flush()\n"
        f"    time.sleep({_TICK})\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    _stall_at(monkeypatch, _STALL_S)
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)
    seen: list[tuple[int, int]] = []

    extracted = extract_text(
        _fake_file(tmp_path, suffix), progress=lambda done, total: seen.append((done, total))
    )

    assert extracted.pages == ("zzcanaryzz",)
    assert seen[-1] == (20, 20)


@pytest.mark.parametrize("suffix", ["pdf", "wav"])
def test_a_reading_that_stops_reporting_is_killed_at_the_deadline_of_a_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """Three units, then silence: the child is killed about one deadline after the third."""
    _fake_child(
        monkeypatch,
        "for done in range(4):\n"
        "    sys.stderr.write(f'{T} progress {done} 20\\n'); sys.stderr.flush()\n"
        f"    time.sleep({_TICK})\n" + _SILENT + "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    _stall_at(monkeypatch, _STALL_S)
    seen: list[tuple[int, int]] = []
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(
            _fake_file(tmp_path, suffix), progress=lambda done, total: seen.append((done, total))
        )

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < _KILLED_BY_S
    assert seen[-1] == (3, 20)


@pytest.mark.parametrize("suffix", ["pdf", "wav"])
def test_a_child_that_repeats_a_report_without_advancing_buys_no_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    _fake_child(
        monkeypatch,
        "for _ in range(80):\n"
        "    sys.stderr.write(f'{T} progress 1 20\\n'); sys.stderr.flush()\n"
        f"    time.sleep({_TICK})\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    _stall_at(monkeypatch, _STALL_S)
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, suffix))

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < _KILLED_BY_S


def test_a_child_that_never_reports_its_first_unit_is_killed_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_child(monkeypatch, _SILENT + "sys.stdout.write(P('zz'))\n")
    _stall_at(monkeypatch, _STALL_S)
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, "pdf"))

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < _KILLED_BY_S


# The parent does not trust the child's reports: a report that is not credible kills it, so the
# page or minute cap bounds the whole reading whatever the child says. Each child here would run
# for seconds, reporting a unit every tick, so a missing kill shows as DID NOT RAISE.
_LIAR = (
    "for done in range(40):\n"
    "    {report}\n"
    "    sys.stderr.write(f'{{T}} progress {{done}} {{total}}\\n'); sys.stderr.flush()\n"
    f"    time.sleep({_TICK})\n"
    "sys.stdout.write(P('zzcanaryzz'))\n"
)


@pytest.mark.parametrize(
    "suffix, total_expr",
    [
        ("pdf", "1"),  # done runs past a total of one
        ("wav", "1"),
        ("pdf", "1001"),  # a total over the 1,000-page cap
        ("wav", "61"),  # a total over the 60-minute cap
        ("pdf", "done + 10"),  # a total that changes mid-run
        ("wav", "done + 10"),
    ],
)
def test_a_report_that_is_not_credible_kills_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str, total_expr: str
) -> None:
    """Every report renews the deadline here (done grows), so only the checks can stop it."""
    _fake_child(monkeypatch, _LIAR.format(report=f"total = {total_expr}"))
    _stall_at(monkeypatch, _STALL_S)
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, suffix))

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < _KILLED_BY_S


def test_a_report_with_done_equal_to_total_is_credible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_child(monkeypatch, _LIAR.format(report="total = 39"))
    _stall_at(monkeypatch, _STALL_S)
    seen: list[tuple[int, int]] = []

    extract_text(
        _fake_file(tmp_path, "pdf"), progress=lambda done, total: seen.append((done, total))
    )

    assert seen[-1] == (39, 39)


# --- the text layers share one total budget (Plan 0092 review fix, ADR 0043 decision 4) -----------
# A page read from its text layer is announced by the child (``layer``) and so is a page it hands
# to the OCR (``scan``). The time of the text layers adds up to ``EXTRACT_TIMEOUT_S`` for the whole
# document; the OCR's pages keep only the stall window of a unit.
_BUDGET_S = 2.0
_LAYER_PAGES = (
    "sys.stderr.write(f'{T} progress 0 10\\n'); sys.stderr.flush()\n"
    "for done in range(1, 11):\n"
    "    sys.stderr.write(f'{T} layer\\n'); sys.stderr.flush()\n"
    "    time.sleep(0.7)\n"
    "    sys.stderr.write(f'{T} progress {done} 10\\n'); sys.stderr.flush()\n"
    "sys.stdout.write(P('zzcanaryzz'))\n"
)


def test_the_text_layers_of_a_pdf_share_one_total_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten pages, each inside its own window, add up to 7 s: past a 2 s total, refused."""
    _fake_child(monkeypatch, _LAYER_PAGES)
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", _BUDGET_S)
    _stall_at(monkeypatch, 3.0)
    seen: list[tuple[int, int]] = []
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(
            _fake_file(tmp_path, "pdf"), progress=lambda done, total: seen.append((done, total))
        )

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < _BUDGET_S + 2.5
    assert seen[-1][0] < 10


def test_a_text_layer_that_hangs_is_killed_at_the_budget_not_at_the_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 4\\n'); sys.stderr.flush()\n"
        "sys.stderr.write(f'{T} layer\\n'); sys.stderr.flush()\n" + _SILENT,
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.5)
    _stall_at(monkeypatch, 6.0)
    started = time.monotonic()

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, "pdf"))

    assert "tardó demasiado" in raised.value.reason
    assert time.monotonic() - started < 4.5


def test_the_ocr_pages_of_a_pdf_never_spend_the_text_layer_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three quick text pages and five slow scanned ones: 4.8 s in all, 0.9 s of text layers."""
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 8\\n'); sys.stderr.flush()\n"
        "for done in range(1, 9):\n"
        "    if done <= 3:\n"
        "        sys.stderr.write(f'{T} layer\\n'); sys.stderr.flush()\n"
        "        time.sleep(0.3)\n"
        "    else:\n"
        "        sys.stderr.write(f'{T} layer\\n'); sys.stderr.flush()\n"
        "        sys.stderr.write(f'{T} scan\\n'); sys.stderr.flush()\n"
        "        time.sleep(0.7)\n"
        "    sys.stderr.write(f'{T} progress {done} 8\\n'); sys.stderr.flush()\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", _BUDGET_S)
    _stall_at(monkeypatch, 3.0)

    assert extract_text(_fake_file(tmp_path, "pdf")).pages == ("zzcanaryzz",)


def test_a_recording_is_not_given_the_text_layer_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a PDF's child says ``layer``; a recording's minutes keep only their own window."""
    _fake_child(
        monkeypatch,
        "for done in range(1, 6):\n"
        "    sys.stderr.write(f'{T} progress {done} 5\\n'); sys.stderr.flush()\n"
        "    time.sleep(0.7)\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", _BUDGET_S)
    _stall_at(monkeypatch, 3.0)

    assert extract_text(_fake_file(tmp_path, "wav")).pages == ("zzcanaryzz",)


# --- the parent counts the pages (Plan 0092 review fix, security L1) -------------------------------


def test_a_child_that_returns_more_pages_than_the_cap_is_refused_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = ", ".join(["'zz'"] * 1001)
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 1000\\n'); sys.stderr.flush()\n"
        f"sys.stdout.write(P({pages}))\n",
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, "pdf"))
    assert raised.value.reason == "No pude leer ese archivo."


def test_a_child_that_returns_exactly_the_cap_of_pages_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = ", ".join(["'zz'"] * 1000)
    _fake_child(
        monkeypatch,
        "sys.stderr.write(f'{T} progress 0 1000\\n'); sys.stderr.flush()\n"
        f"sys.stdout.write(P({pages}))\n",
    )

    assert len(extract_text(_fake_file(tmp_path, "pdf")).pages) == 1000


def test_a_csv_keeps_its_total_limit_whatever_it_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text, Office and image files are not followed per unit: 30 s in all (shortened here)."""
    _fake_child(
        monkeypatch,
        "for done in range(21):\n"
        "    sys.stderr.write(f'{T} progress {done} 20\\n'); sys.stderr.flush()\n"
        "    time.sleep(0.15)\n"
        "sys.stdout.write(P('zzcanaryzz'))\n",
    )
    _stall_at(monkeypatch, 60.0)
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 1.0)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_fake_file(tmp_path, "csv"))
    assert "tardó demasiado" in raised.value.reason


# --- the child's memory cap (Plan 0092 Task 15, ADR 0043 decision 4) -------------------------------

_TOO_HEAVY = "Ese archivo tiene una página demasiado pesada para leerla; no lo guardo."
# A page of 6300 x 6300 pixels at 200 DPI is rendered whole: 39.7 megapixels, just under the cap.
_NEAR_THE_CAP_PIXELS = 6300


def _scan(path: Path, width: int, height: int) -> Path:
    """An image-only PDF page of *width* x *height* pixels at 200 DPI (the production render)."""
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas, "ZZCANARIO PAGINA", (200, 600), cv2.FONT_HERSHEY_SIMPLEX, 6.0, (0, 0, 0), 12
    )
    Image.fromarray(canvas).save(path, "PDF", resolution=200.0)
    return path


def _photo(path: Path, width: int, height: int) -> Path:
    """A JPEG photograph of *width* x *height* pixels with a line of invented text."""
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    cv2.putText(
        canvas, "ZZCANARIO PAGINA", (200, 600), cv2.FONT_HERSHEY_SIMPLEX, 6.0, (0, 0, 0), 12
    )
    assert cv2.imwrite(str(path), canvas)
    return path


@pytest.mark.parametrize(
    "platform, stored, capped",
    [
        ("win32", "pdf", True),
        ("win32", "image", True),
        ("win32", "docx", False),
        ("win32", "audio", False),
        ("linux", "pdf", False),  # the cap is Windows-only until a Linux host is measured
        ("linux", "image", False),
    ],
)
def test_the_memory_cap_is_given_to_a_pdf_and_an_image_child_on_windows_only(
    monkeypatch: pytest.MonkeyPatch, platform: str, stored: str, capped: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)

    command = document_extract._child_command(_FIXTURES / "canario.bin", stored, "zz")

    assert command[-1].endswith("canario.bin")
    if capped:
        assert list(command[8:10]) == ["--memory-mb", str(settings.document_child_memory_mb)]
    else:
        assert "--memory-mb" not in command


def test_the_memory_cap_has_an_upper_bound_that_no_typo_can_wrap() -> None:
    assert Settings(document_child_memory_mb=65_536).document_child_memory_mb == 65_536
    with pytest.raises(ValidationError):
        Settings(document_child_memory_mb=65_537)
    with pytest.raises(ValidationError):
        Settings(document_child_memory_mb=0)


def test_a_child_s_too_heavy_refusal_is_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_child(
        monkeypatch,
        f"sys.stderr.buffer.write(f'{{T}} refused {_TOO_HEAVY}\\n'.encode())\nraise SystemExit(6)\n",
    )

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(_FIXTURES / "guia-cuidados-rodilla.pdf")
    assert raised.value.reason == _TOO_HEAVY


_WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="the cap is a Windows Job Object; a Linux host is not capped until it is measured",
)


@_WINDOWS_ONLY
@pytest.mark.parametrize("cap_mb", [600, 850], ids=["loading-the-ocr", "reading-the-page"])
def test_a_page_near_the_pixel_cap_is_killed_as_too_heavy_under_a_low_memory_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap_mb: int
) -> None:
    """The page needs about 970 MB; the child, capped far below, dies and the file is refused."""
    monkeypatch.setattr(settings, "document_child_memory_mb", cap_mb)
    # The first page's window includes the OCR models' load, which a busy machine (the whole suite
    # on every core) stretches past 30 s: this test is about memory, not about time.
    monkeypatch.setattr(settings, "document_unit_stall_s", 300.0)
    path = _scan(tmp_path / "enorme.pdf", _NEAR_THE_CAP_PIXELS, _NEAR_THE_CAP_PIXELS)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)

    assert raised.value.reason == _TOO_HEAVY  # not «tardó demasiado»: it died of its cap


@_WINDOWS_ONLY
def test_a_photograph_near_the_pixel_cap_is_killed_as_too_heavy_under_a_low_memory_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image child decodes and reads like a scanned page: about 970 MB for 39.7 MP."""
    monkeypatch.setattr(settings, "document_child_memory_mb", 850)
    # An image has a total limit, not a deadline per page: the OCR load on a busy machine is slow.
    monkeypatch.setattr(document_extract, "EXTRACT_TIMEOUT_S", 300.0)
    path = _photo(tmp_path / "enorme.jpg", _NEAR_THE_CAP_PIXELS, _NEAR_THE_CAP_PIXELS)

    with pytest.raises(DocumentRefusedError) as raised:
        extract_text(path)

    assert raised.value.reason == _TOO_HEAVY


@_WINDOWS_ONLY
def test_a_cap_below_what_the_child_already_holds_still_ends_as_too_heavy() -> None:
    """The verdict needs no new allocation: at 4 MB every allocation after the cap fails."""
    command = [
        sys.executable, "-I", "-m", "server.memory.document_extract",
        "--format", "pdf", "--token", "zz", "--memory-mb", "4",
        str(_FIXTURES / "guia-cuidados-rodilla.pdf"),
    ]  # fmt: skip

    done = subprocess.run(command, capture_output=True, timeout=60, check=False)  # noqa: S603

    assert done.returncode == document_extract._EXIT_REFUSED
    assert f"zz refused {_TOO_HEAVY}".encode() in done.stderr


def test_a_memory_error_is_a_death_of_memory_and_any_other_failure_with_room_left_is_not() -> None:
    """numpy's MemoryError always is; ONNX Runtime's failure only past three quarters of the cap."""
    plenty = 1_000_000  # MB: this process never gets near it

    assert document_extract._died_of_memory(MemoryError(), plenty)
    assert not document_extract._died_of_memory(RuntimeError("bad allocation"), plenty)
    assert not document_extract._died_of_memory(MemoryError(), 0)  # no cap, no verdict


def test_a_rendered_page_is_a_view_of_the_bitmap_that_outlives_the_document(
    tmp_path: Path,
) -> None:
    """No copy of the page: the frame shares the renderer's buffer and keeps it alive."""
    document = pdfium.PdfDocument(_scan(tmp_path / "a4.pdf", 1654, 2339))
    page = document[0]
    frame = document_scanned._render_page(page, 200)
    page.close()
    document.close()

    assert frame.ndim == 3
    assert frame.shape[2] == 3  # BGR, as the OCR reads it (the renderer rounds the size up)
    assert not frame.flags.owndata
    assert int(frame.min()) == 0  # still readable: the black text is in the buffer


# --- the child's side of a range (Plan 0093 Task 4; its parent is ``document_range``) -------------

_GUIDE_PDF = _FIXTURES / "guia-cuidados-rodilla.pdf"


def test_the_child_is_asked_for_a_range_after_its_memory_cap_and_before_the_file() -> None:
    command = document_extract._child_command(_GUIDE_PDF, "pdf", "zz", unit_range=(10, 5))

    assert list(command[-5:-1]) == ["--first", "10", "--count", "5"]
    assert command[-1].endswith(_GUIDE_PDF.name)
    assert "--first" not in document_extract._child_command(_GUIDE_PDF, "pdf", "zz")


def test_the_real_child_emits_exactly_the_pages_of_its_range_with_the_same_protocol_lines() -> None:
    command = [
        sys.executable, "-I", "-m", "server.memory.document_extract",
        "--format", "pdf", "--token", "zz", "--first", "1", "--count", "1", str(_GUIDE_PDF),
    ]  # fmt: skip

    done = subprocess.run(command, capture_output=True, timeout=60, check=False)  # noqa: S603

    assert done.returncode == 0
    lines = done.stdout.splitlines()
    assert len(lines) == 1  # one unit, nothing else on stdout
    assert lines[0].startswith(b"zz unit ")
    unit = json.loads(lines[0].removeprefix(b"zz unit "))
    assert unit["index"] == 1
    assert "cada ocho horas" in unit["text"]
    assert (unit["confidence"], unit["ocr"]) == (None, False)
    protocol = [line for line in done.stderr.splitlines() if line.startswith(b"zz progress")]
    assert protocol == [b"zz progress 0 3", b"zz progress 2 3"]


def test_extract_text_keeps_its_synchronous_whole_file_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``iroko-admin docs add`` reads the whole file with no range and no event loop."""
    seen: list[tuple[object, ...]] = []

    def command(*arguments: object, **options: object) -> Sequence[str]:
        seen.append((*arguments, *options.items()))
        return [sys.executable, "-c", _SAY + "sys.stdout.write(P('zzcanaryzz'))", str(arguments[2])]

    monkeypatch.setattr(document_extract, "_child_command", command)

    assert extract_text(_GUIDE_PDF).pages == ("zzcanaryzz",)
    assert len(seen) == 1
    assert len(seen[0]) == 3  # path, stored format, token: no range
