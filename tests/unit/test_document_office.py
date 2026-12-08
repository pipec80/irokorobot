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
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from docx.table import Table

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
    _rewrite_sheet(path, f"<f>{formula}</f><v></v>", f"<f>{formula}</f><v>{value}</v>")


def _rewrite_sheet(path: Path, old: str, new: str) -> None:
    """Replace *old* by *new* in the saved first sheet's XML."""
    source = zipfile.ZipFile(path).read("xl/worksheets/sheet1.xml").decode()
    assert old in source
    patched = source.replace(old, new)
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


_FORM_GROUPS = (
    (
        "Datos del paciente",
        (("Nombre del paciente", "Canario Uno"), ("Servicio:", "Control anual")),
    ),
    (
        "Contacto",
        (
            ("Teléfono", "555-0101"),
            ("Correo", "canario@example.test"),
            ("Dirección", "Calle Canario 1"),
        ),
    ),
)


def _build_form(path: Path) -> None:
    """A Word form: a title merged across the row, then a vertically merged group column, a label
    column and a value column."""
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    document = Document()
    table = document.add_table(rows=0, cols=3)
    title = table.add_row().cells
    title[0].merge(title[2]).text = "Ficha Clínica Canario"
    for group, fields in _FORM_GROUPS:
        first = len(table.rows)
        for label, value in fields:
            cells = table.add_row().cells
            cells[1].text, cells[2].text = label, value
        table.cell(first, 0).merge(table.cell(first + len(fields) - 1, 0)).text = group
    document.save(str(path))


def test_a_word_form_reads_each_label_with_its_value_and_a_merged_group_on_every_row(
    tmp_path: Path,
) -> None:
    """Plan 0092 Task 9b: a label and its value read «label: value»; a vertically merged cell is
    read once and attached to each row it spans; it is never the label of the whole table."""
    path = tmp_path / "ficha.docx"
    _build_form(path)

    (page,) = docx_pages(path)

    assert page.splitlines() == [
        "Ficha Clínica Canario",
        "Datos del paciente; Nombre del paciente: Canario Uno",
        "Datos del paciente; Servicio: Control anual",
        "Contacto; Teléfono: 555-0101",
        "Contacto; Correo: canario@example.test",
        "Contacto; Dirección: Calle Canario 1",
    ]


def _save_table(path: Path, rows: list[list[str]], *, merge_title: bool = False) -> None:
    """A Word table of *rows* (a row shorter than the widest leaves its last cells empty); with
    *merge_title* the first row's cells are merged across."""
    from docx import Document  # noqa: PLC0415 - heavy import, only the tests that build a file

    document = Document()
    table = document.add_table(rows=len(rows), cols=max(len(row) for row in rows))
    for number, row in enumerate(rows):
        for column, text in enumerate(row):
            table.cell(number, column).text = text
    if merge_title:
        first = table.rows[0].cells
        first[0].merge(first[-1])
    document.save(str(path))


def test_a_uniform_two_column_table_with_no_form_signal_reads_cell_cell(tmp_path: Path) -> None:
    """Review: «all rows of one shape» is read as at Plan 0091, never as label/value pairs."""
    path = tmp_path / "datos.docx"
    _save_table(path, [["Pieza", "Precio"], ["filtro", "$9.990"], ["correa", "$4.500"]])
    other = tmp_path / "semana.docx"
    _save_table(other, [["Lunes", "Gimnasio"], ["Martes", "Piscina"]])

    assert docx_pages(path)[0].splitlines() == [
        "Pieza; Precio",
        "filtro; $9.990",
        "correa; $4.500",
    ]
    assert docx_pages(other)[0].splitlines() == ["Lunes; Gimnasio", "Martes; Piscina"]


def test_a_sparse_row_never_pairs_cells_that_are_not_adjacent(tmp_path: Path) -> None:
    """Review: a note in the third column is not the value of the first (``correa; x``)."""
    path = tmp_path / "dispersa.docx"
    _save_table(path, [["Pieza", "Precio", "Nota"], ["filtro", "$9.990", ""], ["correa", "", "x"]])

    assert docx_pages(path)[0].splitlines() == [
        "Pieza; Precio; Nota",
        "filtro; $9.990",
        "correa; x",
    ]


def test_a_label_ending_in_a_colon_makes_the_table_a_form(tmp_path: Path) -> None:
    path = tmp_path / "colon.docx"
    _save_table(path, [["Nombre:", "Canario Uno"], ["Teléfono", "555-0101"]])

    assert docx_pages(path)[0].splitlines() == ["Nombre: Canario Uno", "Teléfono: 555-0101"]


def test_a_form_with_a_merged_title_pairs_its_rows_but_not_a_sparse_one(tmp_path: Path) -> None:
    path = tmp_path / "titulo.docx"
    _save_table(
        path,
        [
            ["Ficha Canario", "", ""],
            ["Nombre", "Canario Uno", ""],
            ["Teléfono", "", "555-0101"],
        ],
        merge_title=True,
    )

    assert docx_pages(path)[0].splitlines() == [
        "Ficha Canario",
        "Nombre: Canario Uno",
        "Teléfono; 555-0101",
    ]


def test_a_ragged_table_is_a_form(tmp_path: Path) -> None:
    """Rows with a different number of cells (no merge, no colon) are a form too."""
    path = tmp_path / "irregular.docx"
    _save_table(path, [["Ficha", "x"], ["Nombre", "Canario Uno"], ["Edad", "7"]])
    from docx import Document  # noqa: PLC0415 - heavy import, only the tests that build a file

    document = Document(str(path))
    first = document.tables[0].rows[0]
    first._tr.remove(first.cells[1]._tc)
    document.save(str(path))

    assert docx_pages(path)[0].splitlines() == ["Ficha", "Nombre: Canario Uno", "Edad: 7"]


def _mark_as_header(table: Table) -> None:
    """Word's own mark for a header row: ``w:tblHeader`` in the first row's properties."""
    from docx.oxml import OxmlElement  # noqa: PLC0415 - heavy import, only the tests that build

    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))


def test_a_word_table_with_a_marked_header_row_reads_header_value_per_row(tmp_path: Path) -> None:
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "piezas.docx"
    document = Document()
    table = document.add_table(rows=4, cols=3)
    for index, text in enumerate(["Zona", "Pieza", "Precio"]):
        table.cell(0, index).text = text
    table.cell(1, 0).merge(table.cell(2, 0)).text = "Norte"
    table.cell(3, 0).text = "Sur"
    for row, (piece, price) in enumerate(
        [("filtro", "$9.990"), ("correa", "$4.500"), ("bujía", "$2.300")], start=1
    ):
        table.cell(row, 1).text, table.cell(row, 2).text = piece, price
    _mark_as_header(table)
    document.save(str(path))

    (page,) = docx_pages(path)

    assert page.splitlines() == [
        "Zona: Norte; Pieza: filtro; Precio: $9.990",
        "Zona: Norte; Pieza: correa; Precio: $4.500",
        "Zona: Sur; Pieza: bujía; Precio: $2.300",
    ]


def test_a_word_table_with_no_header_row_and_rows_of_one_shape_reads_cell_cell(
    tmp_path: Path,
) -> None:
    """Plan 0091's fallback stays: with no marked header row and not a label/value pair, a row
    reads ``cell; cell`` as before."""
    from docx import Document  # noqa: PLC0415 - heavy import, only the test that builds a file

    path = tmp_path / "tres.docx"
    document = Document()
    table = document.add_table(rows=3, cols=3)
    for row in range(3):
        for column in range(3):
            table.cell(row, column).text = f"zz{'abc'[column]}{row}qq"
    document.save(str(path))

    (page,) = docx_pages(path)

    assert page.splitlines() == [
        "zza0qq; zzb0qq; zzc0qq",
        "zza1qq; zzb1qq; zzc1qq",
        "zza2qq; zzb2qq; zzc2qq",
    ]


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


def test_csv_keeps_one_table_across_blank_rows_and_has_no_heading(tmp_path: Path) -> None:
    """Only a sheet splits at blank rows (it has a sheet heading to hang a title from)."""
    path = tmp_path / "dos.csv"
    path.write_text(
        "Gastos;;\n\nMes;Enero\nluz;10\n\nRepuesto;Cantidad\nmotor;4\n", encoding="utf-8"
    )

    assert csv_pages(path)[0].splitlines() == [
        "Gastos",
        "Mes: luz; Enero: 10",
        "Mes: Repuesto; Enero: Cantidad",
        "Mes: motor; Enero: 4",
    ]


def _save_sheet(path: Path, rows: list[list[object]], merges: tuple[str, ...] = ()) -> None:
    import openpyxl  # noqa: PLC0415 - heavy import, only the tests that build a file

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Inventario"
    for row in rows:
        sheet.append(row)
    for merge in merges:
        sheet.merge_cells(merge)
    workbook.save(path)


_STOCK_ROWS: list[list[object]] = [
    ["Inventario del taller Canario"],
    [],
    ["Herramienta", "Cantidad", "Ubicación"],
    ["Taladro Canario", 3, "Estante A"],
    ["Esmeril de banco", 2, "Estante A"],
    [],
    [],
    ["Repuesto", "Cantidad", "Proveedor"],
    ["Motor 220", 4, "Proveedor Norte"],
    ["Correa dentada", 12, "Proveedor Sur"],
]


def test_xlsx_with_two_tables_apart_by_blank_rows_gives_each_its_header_and_the_title_heads_both(
    tmp_path: Path,
) -> None:
    """Plan 0092 Task 9b: a title row, then two tables apart by blank rows."""
    path = tmp_path / "inventario.xlsx"
    _save_sheet(path, _STOCK_ROWS)

    assert xlsx_pages(path)[0].splitlines() == [
        "## Inventario",
        "### Inventario del taller Canario",
        "Herramienta: Taladro Canario; Cantidad: 3; Ubicación: Estante A",
        "Herramienta: Esmeril de banco; Cantidad: 2; Ubicación: Estante A",
        "Repuesto: Motor 220; Cantidad: 4; Proveedor: Proveedor Norte",
        "Repuesto: Correa dentada; Cantidad: 12; Proveedor: Proveedor Sur",
    ]


def test_xlsx_rows_after_a_blank_row_that_do_not_start_with_a_header_stay_in_their_table(
    tmp_path: Path,
) -> None:
    path = tmp_path / "huecos.xlsx"
    _save_sheet(
        path,
        [["Mes", "Gasto"], ["enero", 10], [], ["febrero", 20], ["marzo", 30]],
    )

    assert xlsx_pages(path)[0].splitlines() == [
        "## Inventario",
        "Mes: enero; Gasto: 10",
        "Mes: febrero; Gasto: 20",
        "Mes: marzo; Gasto: 30",
    ]


def test_xlsx_merged_ranges_are_respected_a_group_reaches_every_row_it_spans(
    tmp_path: Path,
) -> None:
    """A title merged across the row stays one value (a title, not a header row); a vertically
    merged cell is read once and attached to every row of its range."""
    path = tmp_path / "zonas.xlsx"
    _save_sheet(
        path,
        [
            ["Piezas por zona", None, None],
            ["Zona", "Pieza", "Precio"],
            ["Norte", "filtro", 9990],
            [None, "correa", 4500],
            ["Sur", "bujía", 2300],
        ],
        merges=("A1:C1", "A3:A4"),
    )

    assert xlsx_pages(path)[0].splitlines() == [
        "## Inventario",
        "Piezas por zona",
        "Zona: Norte; Pieza: filtro; Precio: 9990",
        "Zona: Norte; Pieza: correa; Precio: 4500",
        "Zona: Sur; Pieza: bujía; Precio: 2300",
    ]


def test_xlsx_a_single_blank_row_never_opens_a_new_table(tmp_path: Path) -> None:
    """Review: a text-only list with one spacer row keeps its header on every row."""
    chores = tmp_path / "tareas.xlsx"
    _save_sheet(
        chores,
        [
            ["Tarea", "Responsable"],
            ["basura", "Canario Uno"],
            ["platos", "Canario Dos"],
            [],
            ["compras", "Canario Uno"],
            ["jardin", "Canario Dos"],
        ],
    )
    states = tmp_path / "estados.xlsx"
    _save_sheet(
        states,
        [["Servicio", "Estado"], ["luz", "pagado"], [], ["agua", "pendiente"], ["gas", "pagado"]],
    )

    assert xlsx_pages(chores)[0].splitlines() == [
        "## Inventario",
        "Tarea: basura; Responsable: Canario Uno",
        "Tarea: platos; Responsable: Canario Dos",
        "Tarea: compras; Responsable: Canario Uno",
        "Tarea: jardin; Responsable: Canario Dos",
    ]
    assert xlsx_pages(states)[0].splitlines() == [
        "## Inventario",
        "Servicio: luz; Estado: pagado",
        "Servicio: agua; Estado: pendiente",
        "Servicio: gas; Estado: pagado",
    ]


def test_xlsx_a_second_table_after_two_blank_rows_has_its_own_title(tmp_path: Path) -> None:
    """One-value rows after a gap and before a header row are that table's title."""
    path = tmp_path / "cuentas.xlsx"
    _save_sheet(
        path,
        [
            ["Servicio", "Estado"],
            ["luz", "pagado"],
            [],
            [],
            ["Otras cuentas"],
            ["Proveedor", "Monto"],
            ["gas", 5],
        ],
    )

    assert xlsx_pages(path)[0].splitlines() == [
        "## Inventario",
        "Servicio: luz; Estado: pagado",
        "### Otras cuentas",
        "Proveedor: gas; Monto: 5",
    ]


def test_xlsx_overlapping_merged_ranges_are_applied_once_and_bounded() -> None:
    """Review: a crafted file with thousands of overlapping spans took minutes. A span over a
    cell already filled by another is skipped; the work is bounded by ``MAX_ROWS`` rows."""
    from server.memory import document_office  # noqa: PLC0415 - the private filler under test

    class CountingRow(list[str]):
        looks = 0

        def __iter__(self) -> Iterator[str]:
            CountingRow.looks += 1
            return super().__iter__()

    grid: list[list[str]] = [CountingRow(["x", "y"]) for _ in range(2000)]
    spans = [(0, 0, 1999)] * 1999

    document_office._fill_merged_rows(grid, spans)

    assert CountingRow.looks <= len(grid)
    assert all(row[0] == "x" for row in grid)


def test_xlsx_a_bad_merge_reference_is_refused_as_unreadable_never_leaked(tmp_path: Path) -> None:
    """Review: ``<mergeCell ref="ZZ"/>`` raised a TypeError out of the reader. openpyxl's own
    row pass parses every merged range, so it cannot be skipped: the file is refused."""
    path = tmp_path / "mala.xlsx"
    _save_sheet(
        path,
        [["Zona", "Pieza"], ["Norte", "filtro"], [None, "correa"]],
        merges=("A2:A3",),
    )
    _rewrite_sheet(path, 'ref="A2:A3"', 'ref="ZZ"')

    assert _reason(xlsx_pages, path) == document_gate.UNREADABLE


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
