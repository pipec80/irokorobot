"""Word, Excel and CSV readers (Plan 0091 Task 4, ADR 0042 decisions 1-2).

Canary files are built inside each test with python-docx and openpyxl; nothing is tracked.
The readers run in the child process in production; here they are called directly.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from typing import TYPE_CHECKING
import zipfile

import pytest
from server.memory import document_gate
from server.memory.document_gate import DocumentRefusedError
from server.memory.document_office import csv_pages, docx_pages, xlsx_pages

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.unit

_ROWS_LIMIT = 20_000
_XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'


def _build_docx(path: Path) -> None:
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    document = Document()
    document.add_heading("Garantía qqlavaqq", level=1)
    document.add_paragraph("Primer párrafo del canario.")
    document.add_paragraph("Segundo párrafo del canario.")
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Pieza"
    table.rows[0].cells[1].text = "Precio"
    table.rows[1].cells[0].text = "filtro"
    table.rows[1].cells[1].text = "$9.990"
    document.save(str(path))


def _build_xlsx(path: Path) -> None:
    import openpyxl  # noqa: PLC0415 - heavy import, only the test that builds a file

    workbook = openpyxl.Workbook()
    first = workbook.active
    assert first is not None
    first.title = "Gastos"
    first.append(["Item", "Base", "Doble"])
    first.append(["arriendo", 5, "=B2*2"])
    first.append([None, None, None])
    first.append(["luz", 2.5, None])
    second = workbook.create_sheet("Fechas")
    second.append(["Evento", "Día"])
    second.append(["cumple", dt.date(2026, 3, 14)])
    workbook.save(str(path))


def _give_cached_value(path: Path, formula: str, value: str) -> None:
    """Rewrite the saved sheet so *formula*'s cell also carries a cached value (as Excel does)."""
    source = zipfile.ZipFile(path).read("xl/worksheets/sheet1.xml").decode()
    empty = f"<f>{formula}</f><v></v>"
    assert empty in source
    patched = source.replace(empty, f"<f>{formula}</f><v>{value}</v>")
    rewritten = io.BytesIO()
    with zipfile.ZipFile(path) as original, zipfile.ZipFile(rewritten, "w") as target:
        for member in original.infolist():
            data = original.read(member.filename)
            if member.filename == "xl/worksheets/sheet1.xml":
                data = patched.encode()
            target.writestr(member, data)
    path.write_bytes(rewritten.getvalue())


def _reason(call: Callable[[Path], tuple[str, ...]], path: Path) -> str:
    with pytest.raises(DocumentRefusedError) as raised:
        call(path)
    return raised.value.reason


# --- Word -----------------------------------------------------------------------------------


def test_docx_keeps_order_headings_and_reads_a_table_row_by_row(tmp_path: Path) -> None:
    path = tmp_path / "garantia.docx"
    _build_docx(path)

    pages = docx_pages(path)

    assert len(pages) == 1
    page = pages[0]
    positions = [
        page.index("# Garantía qqlavaqq"),
        page.index("Primer párrafo del canario."),
        page.index("Segundo párrafo del canario."),
        page.index("Pieza; Precio\nfiltro; $9.990"),
    ]
    assert positions == sorted(positions)


def test_a_word_form_reads_each_row_s_cells_never_a_header_row(tmp_path: Path) -> None:
    """Hardware, 2026-11-30: a Word form's first row (a name repeated in merged-looking cells)
    became every field's label. A Word table is read row by row; a cell that repeats the one
    before it is read once."""
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "ficha.docx"
    document = Document()
    table = document.add_table(rows=3, cols=3)
    for cell in table.rows[0].cells:
        cell.text = "zznombreqq"
    for index, text in enumerate(["Teléfono", "zzfonoqq", "zzfonoqq"]):
        table.rows[1].cells[index].text = text
    table.rows[2].cells[0].text = "Correo"
    table.rows[2].cells[2].text = "zzcorreoqq"
    document.save(str(path))

    (page,) = docx_pages(path)

    assert page.splitlines() == ["zznombreqq", "Teléfono; zzfonoqq", "Correo; zzcorreoqq"]


def _content_control(text: str) -> object:
    """A Word content control (`w:sdt`, a form field) holding one paragraph with *text*."""
    from docx.oxml import parse_xml  # noqa: PLC0415 - heavy import, only the tests that build
    from docx.oxml.ns import nsdecls  # noqa: PLC0415

    return parse_xml(
        f"<w:sdt {nsdecls('w')}><w:sdtPr/><w:sdtContent>"
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:sdtContent></w:sdt>"
    )


def test_docx_reads_the_text_of_content_controls(tmp_path: Path) -> None:
    """Hardware, 2026-11-30: a form-like Word file kept 890 of its 908 characters in content
    controls inside a table, and only 20 characters were stored."""
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "formulario.docx"
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Campo"
    table.cell(0, 1).text = "Valor"
    table.cell(1, 0).text = "Nombre"
    value = table.cell(1, 1)
    value.paragraphs[0]._p.addprevious(_content_control("zzcampoqq"))
    document.element.body.insert(0, _content_control("zzbloqueqq"))
    document.save(str(path))

    (page,) = docx_pages(path)

    assert "zzbloqueqq" in page
    assert "Nombre; zzcampoqq" in page


def test_docx_interleaves_a_table_between_its_paragraphs(tmp_path: Path) -> None:
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "mixed.docx"
    document = Document()
    document.add_paragraph("antes")
    table = document.add_table(rows=2, cols=1)
    table.rows[0].cells[0].text = "Col"
    table.rows[1].cells[0].text = "valor"
    document.add_paragraph("despues")
    document.add_heading("Sub", level=3)
    document.save(str(path))

    page = docx_pages(path)[0]

    assert page.index("antes") < page.index("Col\nvalor") < page.index("despues")
    assert "### Sub" in page


def test_docx_with_no_text_is_empty(tmp_path: Path) -> None:
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "vacio.docx"
    Document().save(str(path))

    assert _reason(docx_pages, path) == document_gate.EMPTY


def test_docx_does_not_follow_a_hyperlink_target(tmp_path: Path) -> None:
    path = tmp_path / "link.docx"
    _build_docx(path)
    rewritten = io.BytesIO()
    with zipfile.ZipFile(path) as original, zipfile.ZipFile(rewritten, "w") as target:
        for member in original.infolist():
            data = original.read(member.filename)
            if member.filename == "word/document.xml":
                text = data.decode()
                link = '<w:hyperlink r:id="rIdZ"><w:r><w:t>visible</w:t></w:r></w:hyperlink>'
                text = text.replace("</w:body>", f"<w:p>{link}</w:p></w:body>")
                data = text.encode()
            target.writestr(member, data)
    path.write_bytes(rewritten.getvalue())

    page = docx_pages(path)[0]

    assert "visible" in page
    assert "rIdZ" not in page


def test_corrupt_docx_is_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "roto.docx"
    path.write_bytes(b"PK\x03\x04" + bytes(range(256)) * 8)

    assert _reason(docx_pages, path) == document_gate.UNREADABLE


# --- Excel ----------------------------------------------------------------------------------


def test_xlsx_gives_one_page_per_sheet_with_cached_values_never_formulas(tmp_path: Path) -> None:
    path = tmp_path / "gastos.xlsx"
    _build_xlsx(path)
    _give_cached_value(path, "B2*2", "10")

    pages = xlsx_pages(path)

    assert len(pages) == 2
    first, second = pages
    assert first.startswith("## Gastos")
    assert "Item: arriendo; Base: 5; Doble: 10" in first
    assert "Item: luz; Base: 2.5" in first
    assert "B2*2" not in first
    assert "=" not in first
    assert second.startswith("## Fechas")
    assert "Evento: cumple; Día: 2026-03-14" in second


def test_xlsx_formula_without_a_cached_value_shows_neither_value_nor_formula(
    tmp_path: Path,
) -> None:
    path = tmp_path / "gastos.xlsx"
    _build_xlsx(path)

    first = xlsx_pages(path)[0]

    assert "B2*2" not in first
    assert "Item: arriendo; Base: 5" in first
    assert "Doble" not in first.split("Item: arriendo")[1].split("\n")[0]


def test_xlsx_past_the_row_limit_is_refused(tmp_path: Path) -> None:
    import openpyxl  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "grande.xlsx"
    workbook = openpyxl.Workbook(write_only=True)
    sheet = workbook.create_sheet("Datos")
    sheet.append(["N"])
    for number in range(_ROWS_LIMIT + 1):
        sheet.append([number])
    workbook.save(str(path))

    assert _reason(xlsx_pages, path) == document_gate.TOO_MANY_ROWS


def test_a_refused_xlsx_closes_its_sheet_stream_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`just gate` saw a ResourceWarning: a sheet refused mid-read kept its stream open."""
    import openpyxl  # noqa: PLC0415 - heavy import, only the test that builds a file
    from openpyxl.worksheet import _read_only  # noqa: PLC0415

    path = tmp_path / "grande.xlsx"
    workbook = openpyxl.Workbook(write_only=True)
    sheet = workbook.create_sheet("Datos")
    sheet.append(["N"])
    for number in range(_ROWS_LIMIT + 1):
        sheet.append([number])
    workbook.save(str(path))
    opened: list[io.IOBase] = []
    real = getattr(_read_only.ReadOnlyWorksheet, "_get_source")  # noqa: B009 - untyped private

    def spy(self: object) -> io.IOBase:
        source: io.IOBase = real(self)
        opened.append(source)
        return source

    monkeypatch.setattr(_read_only.ReadOnlyWorksheet, "_get_source", spy)

    with pytest.raises(DocumentRefusedError) as raised:  # the traceback stays alive here
        xlsx_pages(path)

    assert raised.value.reason == document_gate.TOO_MANY_ROWS
    assert opened
    assert all(source.closed for source in opened)


def test_xlsx_with_no_values_is_empty(tmp_path: Path) -> None:
    import openpyxl  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "vacio.xlsx"
    openpyxl.Workbook().save(str(path))

    assert _reason(xlsx_pages, path) == document_gate.EMPTY


def test_corrupt_xlsx_is_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "roto.xlsx"
    path.write_bytes(b"PK\x03\x04" + bytes(range(256)) * 8)

    assert _reason(xlsx_pages, path) == document_gate.UNREADABLE


# --- CSV ------------------------------------------------------------------------------------


def test_csv_in_windows_1252_with_semicolons_reads_its_accents(tmp_path: Path) -> None:
    path = tmp_path / "excel.csv"
    path.write_bytes("Año;Monto\n2025;1.500\n2026;2.000\n".encode("cp1252"))

    pages = csv_pages(path)

    assert len(pages) == 1
    assert "Año: 2025; Monto: 1.500" in pages[0]
    assert "Año: 2026; Monto: 2.000" in pages[0]


def test_csv_in_utf8_with_commas_and_a_bom_reads_its_accents(tmp_path: Path) -> None:
    path = tmp_path / "datos.csv"
    path.write_bytes('Año,Monto\n2025,"1,500"\n'.encode("utf-8-sig"))

    page = csv_pages(path)[0]

    assert "Año: 2025; Monto: 1,500" in page


def test_csv_skips_empty_cells_and_empty_rows(tmp_path: Path) -> None:
    path = tmp_path / "huecos.csv"
    path.write_text("A;B;C\n1;;3\n;;\n4;5;\n", encoding="utf-8")

    lines = csv_pages(path)[0].splitlines()

    assert lines == ["A: 1; C: 3", "A: 4; B: 5"]


def test_csv_title_row_above_the_table_is_a_plain_line_not_the_headers(tmp_path: Path) -> None:
    # Hardware, 2026-11-30: a one-cell title row above the table became every line's header.
    path = tmp_path / "titulo.csv"
    path.write_text("Gastos;;\n\nMes;Enero;Febrero\nluz;10;20\n", encoding="utf-8")

    lines = csv_pages(path)[0].splitlines()

    assert lines == ["Gastos", "Mes: luz; Enero: 10; Febrero: 20"]


def test_csv_with_a_single_column_keeps_its_first_row_as_the_header(tmp_path: Path) -> None:
    path = tmp_path / "columna.csv"
    path.write_text("Nombre\nAna\nLuis\n", encoding="utf-8")

    assert csv_pages(path)[0].splitlines() == ["Nombre: Ana", "Nombre: Luis"]


def test_xlsx_title_row_above_the_table_is_a_plain_line_not_the_headers(tmp_path: Path) -> None:
    import openpyxl  # noqa: PLC0415 - heavy import, only the test that builds a file

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Hoja"
    sheet.append(["Gastos"])
    sheet.append(["Mes", "Enero"])
    sheet.append(["luz", 10])
    path = tmp_path / "titulo.xlsx"
    workbook.save(path)

    assert xlsx_pages(path)[0].splitlines() == ["## Hoja", "Gastos", "Mes: luz; Enero: 10"]


def test_csv_past_the_row_limit_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "grande.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["N"])
        writer.writerows([number] for number in range(_ROWS_LIMIT + 1))

    assert _reason(csv_pages, path) == document_gate.TOO_MANY_ROWS


def test_csv_at_the_row_limit_is_read(tmp_path: Path) -> None:
    path = tmp_path / "justo.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["N"])
        writer.writerows([number] for number in range(1, _ROWS_LIMIT + 1))

    assert csv_pages(path)[0].splitlines()[-1] == f"N: {_ROWS_LIMIT}"


def test_csv_with_nothing_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "vacio.csv"
    path.write_text("\n\n", encoding="utf-8")

    assert _reason(csv_pages, path) == document_gate.EMPTY


def test_csv_with_a_nul_byte_is_not_what_it_says(tmp_path: Path) -> None:
    path = tmp_path / "binario.csv"
    path.write_bytes(b"A;B\n1;\x002\n")

    assert _reason(csv_pages, path) == document_gate.NOT_WHAT_IT_SAYS


# --- external entities ---------------------------------------------------------------------


def _with_entity(path: Path, part: str, secret_file: Path, placeholder: str) -> None:
    """Rewrite *part* of the zip *path* so *placeholder* becomes an external entity reference."""
    doctype = f'<!DOCTYPE d [<!ENTITY xxe SYSTEM "{secret_file.as_uri()}">]>'
    rewritten = io.BytesIO()
    with zipfile.ZipFile(path) as original, zipfile.ZipFile(rewritten, "w") as target:
        for member in original.infolist():
            data = original.read(member.filename)
            if member.filename == part:
                text = data.decode()
                head, _, rest = text.partition("?>")
                text = f"{head}?>{doctype}{rest}".replace(placeholder, "&xxe;")
                data = text.encode()
            target.writestr(member, data)
    path.write_bytes(rewritten.getvalue())


def test_docx_never_resolves_an_external_entity(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("zzsecretzz", encoding="utf-8")
    path = tmp_path / "xxe.docx"
    _build_docx(path)
    _with_entity(path, "word/document.xml", secret, "Primer párrafo del canario.")

    try:
        pages = docx_pages(path)
    except DocumentRefusedError:
        return
    assert "zzsecretzz" not in "".join(pages)


def test_xlsx_never_resolves_an_external_entity(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("zzsecretzz", encoding="utf-8")
    path = tmp_path / "xxe.xlsx"
    _build_xlsx(path)
    _with_entity(path, "xl/worksheets/sheet1.xml", secret, "arriendo")

    try:
        pages = xlsx_pages(path)
    except DocumentRefusedError:
        return
    assert "zzsecretzz" not in "".join(pages)
