"""Word, Excel and CSV readers, run in the child process (Plan 0091 Task 4, ADR 0042).

Each reader turns one loaded file into the text of its pages. Nothing of the file is followed,
executed or opened: no hyperlink target, no embedded object, no image, no formula (only the value
a spreadsheet cached when it was saved). A table row reads ``Header: value; Header: value`` so a
section cut from it still says what each figure is. Every refusal is one of the closed Spanish
reasons of ``document_gate``; nothing here logs a text.

Parsers are imported inside the functions that use them: only the child imports them.
"""

from __future__ import annotations

from contextlib import closing
import csv
from dataclasses import dataclass
import datetime as dt
import io
import re
from typing import TYPE_CHECKING, Final, Protocol, cast
import zipfile

from server.memory.document_gate import (
    EMPTY,
    NOT_WHAT_IT_SAYS,
    TOO_MANY_ROWS,
    UNREADABLE,
    DocumentRefusedError,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import Path
    from typing import IO

__all__ = ["CELL_SEPARATOR", "csv_pages", "docx_pages", "xlsx_pages"]

#: The most data rows a sheet or a CSV may have (ADR 0042 table).
MAX_ROWS: Final = 20_000
_DELIMITERS: Final = ";,"
_SNIFF_CHARS: Final = 65_536
_HEADING: Final = re.compile(r"Heading (\d)")
#: How a table row joins its cells (``Header: value; Header: value``). The one place it is
#: written: the sections and the index split a row by it, and import it from here.
CELL_SEPARATOR: Final = "; "
# The title of a sheet with several tables heads them, one level under the sheet's own ``##``.
_TITLE_HEADING: Final = "###"
# Blank rows in a row that end a table: one spacer row stays inside it.
_TABLE_GAP: Final = 2
_YES: Final = "Sí"
_NO: Final = "No"
# A float this large or small is no longer whole in a double; print it with 15 digits instead.
_WHOLE_FLOAT_BELOW: Final = 1e15


def _number_text(value: float) -> str:
    """A float without ``.0`` when it is whole."""
    if value.is_integer() and abs(value) < _WHOLE_FLOAT_BELOW:
        return str(int(value))
    return f"{value:.15g}"


def _moment_text(value: dt.date | dt.time) -> str:
    """A date as ISO; a date-time as ISO date alone at midnight, else with its time."""
    if isinstance(value, dt.datetime):
        if value.time() == dt.time():
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="seconds")
    return value.isoformat()


def _cell_text(value: object) -> str:
    """One cell as plain text: whole numbers without ``.0``, dates as ISO, white space folded."""
    match value:
        case None:
            return ""
        case bool():
            return _YES if value else _NO
        case int():
            return str(value)
        case float():
            return _number_text(value)
        case dt.date() | dt.time():
            return _moment_text(value)
        case _:
            return " ".join(str(value).split())


def _record(headers: Sequence[str], cells: Sequence[str]) -> str:
    """``Header: value`` for each non-empty cell; a cell with no header reads as its value."""
    parts: list[str] = []
    for index, cell in enumerate(cells):
        if not cell:
            continue
        header = headers[index] if index < len(headers) else ""
        parts.append(f"{header}: {cell}" if header else cell)
    return CELL_SEPARATOR.join(parts)


def _filled(cells: Sequence[str]) -> int:
    """How many cells hold a value."""
    return sum(1 for cell in cells if cell)


def _text_rows(rows: Iterable[Sequence[object]]) -> list[list[str]]:
    """Every row as its cells' text, empty rows kept (they bound the tables of a sheet).

    Raises:
        DocumentRefusedError: ``TOO_MANY_ROWS`` past ``MAX_ROWS`` data rows (empty ones count,
            so a file of empty rows cannot keep the reader busy).
    """
    grid: list[list[str]] = []
    for count, row in enumerate(rows, start=1):
        if count > MAX_ROWS + 1:
            raise DocumentRefusedError(TOO_MANY_ROWS)
        grid.append([_cell_text(value) for value in row])
    return grid


@dataclass(frozen=True)
class _Table:
    """A table of a sheet or a CSV: the row that names its columns and the rows under it."""

    headers: list[str]
    rows: list[list[str]]
    title: list[list[str]]


def _is_header(cells: Sequence[str]) -> bool:
    """A row that names columns: two values or more, all words (a letter in each), none repeated."""
    filled = [cell for cell in cells if cell]
    return (
        len(filled) > 1
        and all(any(char.isalpha() for char in cell) for cell in filled)
        and len(set(filled)) == len(filled)
    )


def _header_after_titles(grid: Sequence[Sequence[str]], index: int) -> int | None:
    """The index of the header row of a table that starts at row *index*, or ``None``.

    A new table is zero or more one-value rows (its title) and then a header-like row with a row
    after it.
    """
    while index < len(grid) and _filled(grid[index]) == 1:
        index += 1
    if index + 1 < len(grid) and _is_header(grid[index]) and any(grid[index + 1]):
        return index
    return None


def _split_tables(
    grid: Sequence[Sequence[str]], *, several: bool
) -> tuple[list[list[str]], list[_Table]]:
    """The one-value rows above the first table, and the tables.

    The first row with two values or more names the first table's columns. With *several*, after
    ``_TABLE_GAP`` blank rows or more, one-value rows and a header-like row (see
    ``_header_after_titles``) open the next table, the one-value rows being its title. A single
    blank row never ends a table: the rows after it stay under the same header. A sheet that
    never has two values in a row is one column: its first row names it.
    """
    above: list[list[str]] = []
    heads: list[list[str]] = []
    bodies: list[list[list[str]]] = []
    titles: list[list[list[str]]] = []
    blanks = 0
    index = 0
    while index < len(grid):
        cells = list(grid[index])
        index += 1
        if not any(cells):
            blanks += 1
            continue
        gap, blanks = blanks, 0
        header = None
        if heads and several and gap >= _TABLE_GAP:
            header = _header_after_titles(grid, index - 1)
        if header is not None:
            titles.append([list(row) for row in grid[index - 1 : header]])
            heads.append(list(grid[header]))
            bodies.append([])
            index = header + 1
        elif not heads and _filled(cells) > 1:
            heads.append(cells)
            bodies.append([])
            titles.append([])
        elif heads:
            bodies[-1].append(cells)
        else:
            above.append(cells)
    if not heads and above:
        heads, bodies, titles, above = [above[0]], [above[1:]], [[]], []
    tables = [
        _Table(head, body, title) for head, body, title in zip(heads, bodies, titles, strict=True)
    ]
    return above, tables


def _plain_line(cells: Iterable[str]) -> str:
    """The cells with a value, as one line."""
    return CELL_SEPARATOR.join(cell for cell in cells if cell)


def _table_lines(grid: Sequence[Sequence[str]], *, several: bool = False) -> list[str]:
    """The lines of a sheet or a CSV: its tables, each under its own header row.

    One-value rows above the first table (a title, a note) stay plain lines, but with *several*
    tables the first of them is their ``###`` heading; so is the first title row of a later
    table. Each later row reads ``Header: value``. A table with a header row only keeps that row
    as one plain line (it may be a note).
    """
    above, tables = _split_tables(grid, several=several)
    lines = [_plain_line(row) for row in above]
    if len(tables) > 1 and lines:
        lines[0] = f"{_TITLE_HEADING} {lines[0]}"
    for table in tables:
        title = [_plain_line(row) for row in table.title]
        if title:
            title[0] = f"{_TITLE_HEADING} {title[0]}"
        data = [_record(table.headers, cells) for cells in table.rows]
        lines += [*title, *(data or [_plain_line(table.headers)])]
    return lines


class _SheetSource(Protocol):
    """What this reader uses of a read-only sheet besides its rows: the stream of its XML."""

    def _get_source(self) -> IO[bytes]:
        """Open the sheet's XML (the caller closes it)."""
        ...


def _merged_spans(sheet: _SheetSource) -> list[tuple[int, int, int]]:
    """A read-only sheet's vertical merged ranges as ``(first row, column, last row)``, from 0.

    A read-only sheet does not give its merged ranges, so the ``mergeCell`` tags are read from
    the sheet's XML (the same parser the sheet uses); nothing is followed or evaluated.
    """
    from openpyxl.worksheet.cell_range import CellRange  # noqa: PLC0415 - only the child parses
    from openpyxl.xml.constants import SHEET_MAIN_NS  # noqa: PLC0415 - only the child parses
    from openpyxl.xml.functions import iterparse  # noqa: PLC0415 - only the child parses

    tag = f"{{{SHEET_MAIN_NS}}}mergeCell"
    spans: list[tuple[int, int, int]] = []
    # openpyxl gives a read-only sheet's merged ranges no public way out; its XML is reopened.
    with closing(sheet._get_source()) as source:
        for _, element in iterparse(source):
            reference = element.get("ref")
            if element.tag == tag and reference and len(spans) < MAX_ROWS:
                # Valid: openpyxl's own row pass has parsed every ``mergeCell`` already.
                merged = CellRange(reference)
                if merged.max_row > merged.min_row:
                    spans.append((merged.min_row - 1, merged.min_col - 1, merged.max_row - 1))
            element.clear()
    return spans


def _fill_merged_rows(grid: list[list[str]], spans: Iterable[tuple[int, int, int]]) -> None:
    """Give every row a vertically merged cell spans its value (kept only by the first row).

    A row that is empty otherwise stays empty: it bounds a table. The work is bounded: a span
    over a cell another span already covers is skipped, and the spans together touch at most
    ``MAX_ROWS`` rows (a crafted file of overlapping ranges cannot keep the reader busy).
    """
    covered: set[tuple[int, int]] = set()
    budget = MAX_ROWS
    for first, column, last in spans:
        if first >= len(grid) or column >= len(grid[first]) or not grid[first][column]:
            continue
        rows = range(first + 1, min(last, len(grid) - 1) + 1)
        if len(rows) > budget:
            break
        budget -= len(rows)
        cells = {(number, column) for number in rows}
        if covered & cells:
            continue
        covered |= cells
        value = grid[first][column]
        for number in rows:
            row = grid[number]
            if any(row):
                row.extend([""] * (column + 1 - len(row)))
                row[column] = row[column] or value


def _heading_level(style_name: str) -> int:
    """The Markdown level of a Word style: ``Title`` is 1, ``Heading N`` is N, else 0."""
    if style_name == "Title":
        return 1
    found = _HEADING.fullmatch(style_name)
    return int(found.group(1)) if found else 0


def docx_pages(path: Path) -> tuple[str, ...]:
    """The text of a Word file as one page, in document order.

    Paragraphs and tables are interleaved as the body has them. A ``Title`` or ``Heading N``
    paragraph becomes a Markdown heading; each table row is one line (see ``_word_table_lines``:
    ``label: value`` for a form, ``Header: value`` under a header row Word marks, else
    ``cell; cell``; a Word table is often a form, so no row is guessed to be a header). No
    hyperlink target, embedded object or image is read.

    Args:
        path: A ``.docx`` that passed the gate.

    Returns:
        A tuple with the one page.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` for a malformed file, ``EMPTY`` with no text.
    """
    from docx import Document  # noqa: PLC0415 - only the child parses
    from docx.opc.exceptions import PackageNotFoundError  # noqa: PLC0415 - only the child parses
    from docx.text.paragraph import Paragraph  # noqa: PLC0415 - only the child parses

    try:
        document = Document(str(path))
        blocks: list[str] = []
        for block in _body_blocks(document.element.body):
            if block.tag == _w("tbl"):
                blocks.append("\n".join(_word_table_lines(block)))
                continue
            text = " ".join(_paragraph_text(block).split())
            if not text:
                continue
            style = Paragraph(block, document).style  # type: ignore[arg-type]  # a w:p element
            level = _heading_level((style.name if style is not None else None) or "")
            blocks.append(f"{'#' * level} {text}" if level else text)
    except (
        PackageNotFoundError,
        zipfile.BadZipFile,
        KeyError,
        ValueError,
        OSError,
        SyntaxError,
    ) as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    page = "\n\n".join(block for block in blocks if block).strip()
    if not page:
        raise DocumentRefusedError(EMPTY)
    return (page,)


# The body is walked as XML, not through python-docx's objects: a form-like file keeps its text in
# content controls (`w:sdt`), which python-docx's paragraphs, cells and body iteration skip
# (hardware, 2026-11-30: 890 of a file's 908 characters).
_WORD_NS: Final = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _w(tag: str) -> str:
    """The Clark name of a WordprocessingML tag."""
    return f"{{{_WORD_NS}}}{tag}"


class _Element(Protocol):
    """What this reader uses of an lxml element (python-docx's elements are lxml ones)."""

    tag: str
    text: str | None

    def __iter__(self) -> Iterator[_Element]:
        """Its children."""
        ...

    def iter(self, tag: str) -> Iterator[_Element]:
        """Its descendants with *tag*, itself included."""
        ...

    def iterchildren(self, tag: str) -> Iterator[_Element]:
        """Its children with *tag*."""
        ...

    def find(self, path: str) -> _Element | None:
        """Its first child at *path*."""
        ...

    def get(self, key: str) -> str | None:
        """The value of its attribute *key*."""
        ...


def _unwrapped(container: _Element, wanted: str) -> Iterator[_Element]:
    """*container*'s children with tag *wanted*, entering every content control on the way."""
    for child in container:
        if child.tag == wanted:
            yield child
        elif child.tag == _w("sdt") and (content := child.find(_w("sdtContent"))) is not None:
            yield from _unwrapped(content, wanted)


def _body_blocks(body: _Element) -> Iterator[_Element]:
    """The body's paragraphs and tables in order, those inside content controls included."""
    for child in body:
        if child.tag in (_w("p"), _w("tbl")):
            yield child
        elif child.tag == _w("sdt") and (content := child.find(_w("sdtContent"))) is not None:
            yield from _body_blocks(content)


def _paragraph_text(paragraph: _Element) -> str:
    """Every run's text of a paragraph, those inside content controls included."""
    parts: list[str] = []
    for node in paragraph.iter("*"):
        if node.tag == _w("t"):
            parts.append(node.text or "")
        elif node.tag in (_w("tab"), _w("br"), _w("cr")):
            parts.append(" ")
    return "".join(parts)


def _distinct(cells: Iterable[str]) -> list[str]:
    """The cells with a value, a cell repeating the one before it read once.

    A Word table is often a form, not a sheet: merged-looking cells repeat their text
    (hardware, 2026-11-30).
    """
    kept: list[str] = []
    for cell in cells:
        if cell and (not kept or kept[-1] != cell):
            kept.append(cell)
    return kept


@dataclass(frozen=True)
class _WordCell:
    """A cell of a Word row: its first grid column, its text, and whether a vertical merge
    covers it (a merged cell below the first one carries the first one's text)."""

    column: int
    text: str
    merged: bool
    span: int = 1


# A grid span past this is a malformed (or hostile) file: it only positions the columns.
_MAX_SPAN: Final = 64
# The first row of a vertical merge says ``w:val="restart"``; the rows it spans say nothing.
_RESTART: Final = "restart"
# A label and its value.
_PAIR: Final = 2


def _word_rows(table: _Element) -> list[list[_WordCell]]:
    """A Word table's rows with each cell's grid column; vertically merged cells carry the text
    of the cell they continue (``w:vMerge`` without ``restart``), so a group is read once and
    reaches every row it spans. Nothing but the table's own XML is read."""
    rows: list[list[_WordCell]] = []
    above: dict[int, str] = {}
    for row in table.iterchildren(_w("tr")):
        cells: list[_WordCell] = []
        current: dict[int, str] = {}
        column = 0
        for cell in _unwrapped(row, _w("tc")):
            properties = cell.find(_w("tcPr"))
            merge = properties.find(_w("vMerge")) if properties is not None else None
            span = properties.find(_w("gridSpan")) if properties is not None else None
            text = " ".join(" ".join(_paragraph_text(p) for p in cell.iter(_w("p"))).split())
            if merge is not None and merge.get(_w("val")) != _RESTART:
                text = above.get(column, "")
            width = span.get(_w("val")) if span is not None else None
            columns = min(max(int(width), 1), _MAX_SPAN) if width else 1
            cells.append(_WordCell(column, text, merge is not None, columns))
            current[column] = text
            column += columns
        above = current
        rows.append(cells)
    return rows


def _is_marked_header(table: _Element) -> bool:
    """Word marks a header row itself (``w:tblHeader``, «repeat as header row»): the table's
    first row is one only when the file says so, never by a guess."""
    first = next(table.iterchildren(_w("tr")), None)
    properties = first.find(_w("trPr")) if first is not None else None
    return properties is not None and properties.find(_w("tblHeader")) is not None


def _columns(cells: Iterable[_WordCell], *, merged: bool) -> list[str]:
    """A row's texts at their grid columns, an empty text where no cell starts; the vertically
    merged cells only when *merged* (a merged cell is never a column's header)."""
    placed = {cell.column: cell.text for cell in cells if merged or not cell.merged}
    return [placed.get(column, "") for column in range(max(placed, default=-1) + 1)]


def _looks_like_form(rows: Sequence[Sequence[_WordCell]]) -> bool:
    """The table shows a form's signal: a merged cell (vertical or across), rows of different
    widths (a title row, a short row), or a text ending in a colon. A uniform grid with none of
    them may be a data table, whose first row is no label: it reads ``cell; cell``."""
    cells = [cell for row in rows for cell in row]
    return (
        any(cell.merged or cell.span > 1 for cell in cells)
        or len({len(row) for row in rows}) > 1
        or any(cell.text.endswith(":") for cell in cells)
    )


def _adjacent_pair(cells: Sequence[_WordCell]) -> tuple[str, str] | None:
    """A label and its value: the row's only two filled cells, next to each other (a cell
    repeating the one before it is read once; an empty cell between them is no pair)."""
    texts = [cell.text for cell in cells if not cell.merged]
    kept = [text for index, text in enumerate(texts) if not index or text != texts[index - 1]]
    filled = [index for index, text in enumerate(kept) if text]
    if len(filled) == _PAIR and filled[1] == filled[0] + 1:
        return kept[filled[0]], kept[filled[1]]
    return None


def _word_row_line(cells: Sequence[_WordCell], *, form: bool) -> str:
    """A row without a header row: a merged group first, then ``label: value`` in a form for a
    row with a label and its value next to each other (a trailing colon of the label is
    dropped), else ``cell; cell``."""
    group = _distinct(cell.text for cell in cells if cell.merged)
    pair = _adjacent_pair(cells) if form else None
    if pair is None:
        rest = _distinct(cell.text for cell in cells if not cell.merged)
    else:
        label, value = pair
        rest = [f"{label.removesuffix(':').rstrip() or label}: {value}"]
    return CELL_SEPARATOR.join([*group, *rest])


def _word_table_lines(table: _Element) -> list[str]:
    """The lines of a Word table, one per row.

    With a header row Word marks (``w:tblHeader``) and two names or more, each later row reads
    ``Header: value``, as an Excel sheet does. Otherwise a row reads on its own: in a table that
    looks like a form (``_looks_like_form``) a row of a label and its value is ``label: value``;
    any other row, and every row of a uniform grid, is ``cell; cell`` (Plan 0091's fallback). A
    vertically merged cell is read once and joins every row it spans; it is never a header of
    the table.
    """
    rows = _word_rows(table)
    if len(rows) > 1 and _is_marked_header(table):
        headers = _columns(rows[0], merged=False)
        if _filled(headers) > 1:
            lines = (_record(headers, _columns(row, merged=True)) for row in rows[1:])
            return [line for line in lines if line]
    form = _looks_like_form(rows)
    return [line for row in rows if (line := _word_row_line(row, form=form))]


def xlsx_pages(path: Path) -> tuple[str, ...]:
    """The text of an Excel file: one page per sheet, each starting with ``## <sheet title>``.

    Only the values the file cached are read (``data_only``): a formula is never evaluated and
    never shown, and external links are not kept. A sheet's first row with two values or more
    names its columns (a one-value title above it stays a plain line); each later row reads
    ``Header: value; Header: value`` without its empty cells. A vertically merged cell reaches
    every row of its range. Tables apart by blank rows each have their own header row (a row of
    words, all different, after a blank row and before another row); the title above them then
    is their ``###`` heading.

    Args:
        path: An ``.xlsx`` that passed the gate.

    Returns:
        One page per sheet that holds values.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` for a malformed file, ``TOO_MANY_ROWS`` for a sheet
            past ``MAX_ROWS`` data rows, ``EMPTY`` when no sheet holds a value.
    """
    import openpyxl  # noqa: PLC0415 - only the child parses
    from openpyxl.utils.exceptions import InvalidFileException  # noqa: PLC0415

    pages: list[str] = []
    try:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in workbook.worksheets:
                # Closed at once even when a sheet is refused mid-read: a read-only sheet keeps
                # its stream (and the file) open until its row generator ends.
                with closing(sheet.iter_rows(values_only=True)) as rows:
                    grid = _text_rows(rows)
                # In read-only mode the sheet is a ReadOnlyWorksheet; the stubs type it as a generic
                # worksheet without `_get_source`.
                _fill_merged_rows(grid, _merged_spans(cast("_SheetSource", sheet)))
                if lines := _table_lines(grid, several=True):
                    pages.append("\n".join([f"## {sheet.title}", *lines]))
        finally:
            workbook.close()
    except (
        InvalidFileException,
        zipfile.BadZipFile,
        KeyError,
        TypeError,  # openpyxl's own parse of a malformed ``mergeCell`` ref (``ZZ``)
        ValueError,
        OSError,
        SyntaxError,
    ) as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not pages:
        raise DocumentRefusedError(EMPTY)
    return tuple(pages)


def _decode_csv(raw: bytes) -> str:
    """UTF-8 (a BOM is accepted), else Windows-1252, Excel's Spanish export."""
    if b"\x00" in raw:
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise DocumentRefusedError(NOT_WHAT_IT_SAYS) from exc


def _delimiter(text: str) -> str:
    """``;`` or ``,``: what the sniffer finds, else whichever is more frequent in the first line."""
    try:
        return csv.Sniffer().sniff(text[:_SNIFF_CHARS], delimiters=_DELIMITERS).delimiter
    except csv.Error:
        first = text.partition("\n")[0]
        return ";" if first.count(";") > first.count(",") else ","


def csv_pages(path: Path) -> tuple[str, ...]:
    """The text of a CSV as one page: its header row names the columns, each later row a line.

    The header row is found as in a sheet: the first row with two values or more.

    Args:
        path: A ``.csv`` that passed the gate.

    Returns:
        A tuple with the one page.

    Raises:
        DocumentRefusedError: ``UNREADABLE`` for a file that cannot be read, ``NOT_WHAT_IT_SAYS``
            for binary bytes, ``TOO_MANY_ROWS`` past ``MAX_ROWS`` data rows, ``EMPTY`` with no
            value.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    text = _decode_csv(raw)
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text))
        lines = _table_lines(_text_rows(reader))
    except csv.Error as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not lines:
        raise DocumentRefusedError(EMPTY)
    return ("\n".join(lines),)
