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
import datetime as dt
import io
import re
from typing import TYPE_CHECKING, Final, Protocol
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

__all__ = ["csv_pages", "docx_pages", "xlsx_pages"]

#: The most data rows a sheet or a CSV may have (ADR 0042 table).
MAX_ROWS: Final = 20_000
_DELIMITERS: Final = ";,"
_SNIFF_CHARS: Final = 65_536
_HEADING: Final = re.compile(r"Heading (\d)")
_SEPARATOR: Final = "; "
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
    return _SEPARATOR.join(parts)


def _filled(cells: Sequence[str]) -> int:
    """How many cells hold a value."""
    return sum(1 for cell in cells if cell)


def _records(rows: Iterable[Sequence[object]]) -> list[str]:
    """The lines of a table: its first row with two values or more names the columns.

    One-value rows above it (a title, a note) stay plain lines; each later row reads
    ``Header: value``. A table that never has two values in a row is one column: its first row
    names it. A table with a header row only keeps that row as one plain line (it may be a note).

    Raises:
        DocumentRefusedError: ``TOO_MANY_ROWS`` past ``MAX_ROWS`` data rows (empty ones count,
            so a file of empty rows cannot keep the reader busy).
    """
    headers: list[str] | None = None
    above: list[list[str]] = []
    data: list[str] = []
    for count, row in enumerate(rows, start=1):
        if count > MAX_ROWS + 1:
            raise DocumentRefusedError(TOO_MANY_ROWS)
        cells = [_cell_text(value) for value in row]
        if not any(cells):
            continue
        if headers is not None:
            data.append(_record(headers, cells))
        elif _filled(cells) > 1:
            headers = cells
        else:
            above.append(cells)
    if headers is None:
        if not above:
            return []
        headers, *rest = above
        above = []
        data = [_record(headers, cells) for cells in rest]
    notes = [_SEPARATOR.join(cell for cell in line if cell) for line in above]
    return [*notes, *(data or [_SEPARATOR.join(cell for cell in headers if cell)])]


def _heading_level(style_name: str) -> int:
    """The Markdown level of a Word style: ``Title`` is 1, ``Heading N`` is N, else 0."""
    if style_name == "Title":
        return 1
    found = _HEADING.fullmatch(style_name)
    return int(found.group(1)) if found else 0


def docx_pages(path: Path) -> tuple[str, ...]:
    """The text of a Word file as one page, in document order.

    Paragraphs and tables are interleaved as the body has them. A ``Title`` or ``Heading N``
    paragraph becomes a Markdown heading; each table row is one line, ``cell; cell`` (a Word
    table is often a form, so no row is taken as the others' header). No hyperlink target,
    embedded object or image is read.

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
                rows = (_row_line(_row_texts(row)) for row in block.iterchildren(_w("tr")))
                blocks.append("\n".join(row for row in rows if row))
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


def _row_line(cells: Sequence[str]) -> str:
    """A Word row as ``cell; cell``: empty cells left out, a cell repeating the one before read once.

    A Word table is often a form, not a sheet: its first row is no header for the others
    (hardware, 2026-11-30), and merged cells repeat their text in each cell python-docx sees.
    """
    kept: list[str] = []
    for cell in cells:
        if cell and (not kept or kept[-1] != cell):
            kept.append(cell)
    return _SEPARATOR.join(kept)


def _row_texts(row: _Element) -> list[str]:
    """A Word row's cell texts, each cell's paragraphs (and nested tables) joined by spaces."""
    return [
        " ".join(" ".join(_paragraph_text(p) for p in cell.iter(_w("p"))).split())
        for cell in _unwrapped(row, _w("tc"))
    ]


def xlsx_pages(path: Path) -> tuple[str, ...]:
    """The text of an Excel file: one page per sheet, each starting with ``## <sheet title>``.

    Only the values the file cached are read (``data_only``): a formula is never evaluated and
    never shown, and external links are not kept. A sheet's first row with two values or more
    names its columns (a one-value title above it stays a plain line); each later row reads
    ``Header: value; Header: value`` without its empty cells.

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
                    lines = _records(rows)
                if lines:
                    pages.append("\n".join([f"## {sheet.title}", *lines]))
        finally:
            workbook.close()
    except (
        InvalidFileException,
        zipfile.BadZipFile,
        KeyError,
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
        lines = _records(reader)
    except csv.Error as exc:
        raise DocumentRefusedError(UNREADABLE) from exc
    if not lines:
        raise DocumentRefusedError(EMPTY)
    return ("\n".join(lines),)
