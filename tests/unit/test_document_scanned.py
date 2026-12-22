"""Plan 0091 Task 6: a scanned PDF's text, with a fake renderer and a fake OCR.

The PDFs are blank pages written by pypdf (their pages are real, so ``pypdfium2`` opens them);
the rendering and the reading are replaced where a test needs a page with ink or a line of text.
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image
from pypdf import PdfWriter
import pytest
from server.memory import document_extract, document_scanned
from server.memory.document_gate import (
    ACTIVE,
    NO_TEXT,
    TOO_MANY_PAGES,
    UNREADABLE,
    DocumentRefusedError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pypdf.annotations import Link

pytestmark = pytest.mark.unit

_TOO_MANY = "Ese PDF pasa de 1.000 páginas; no lo leo."
_GUIDE = Path(__file__).parents[1] / "fixtures" / "documents" / "guia-cuidados-rodilla.pdf"


def _blank_pdf(path: Path, pages: int) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _launch_link() -> Link:
    """A link that starts a program: active content, unlike one that only points."""
    from pypdf.annotations import Link  # noqa: PLC0415 - only two tests build a link
    from pypdf.generic import DictionaryObject, NameObject  # noqa: PLC0415

    link = Link(rect=(10, 10, 100, 40), url="http://zz.invalid/x")
    action = link["/A"]
    assert isinstance(action, DictionaryObject)
    action[NameObject("/S")] = NameObject("/Launch")
    return link


def _inked() -> np.ndarray:
    """A frame that is not uniform: something is drawn on it."""
    frame = np.full((40, 60, 3), 255, dtype=np.uint8)
    frame[10:20, 10:30] = 0
    return frame


def _white() -> np.ndarray:
    return np.full((40, 60, 3), 255, dtype=np.uint8)


def _feed(monkeypatch: pytest.MonkeyPatch, frames: list[np.ndarray]) -> list[int]:
    """Make the renderer give *frames* in turn; returns the log of pages rendered."""
    rendered: list[int] = []
    queue: Iterator[np.ndarray] = iter(frames)

    def render(_page: object, _dpi: int) -> np.ndarray:
        rendered.append(len(rendered))
        return next(queue)

    monkeypatch.setattr(document_scanned, "_render_page", render)
    return rendered


def _read_with(monkeypatch: pytest.MonkeyPatch, answers: list[list[str]]) -> list[np.ndarray]:
    """Make the OCR answer *answers* in turn; returns the frames it was asked to read.

    The nth answer is read with a confidence of 0.9 - 0.1 * n (none when it has no line).
    """
    asked: list[np.ndarray] = []
    queue: Iterator[tuple[int, list[str]]] = iter(enumerate(answers))

    def ocr(frame: np.ndarray) -> tuple[str, float | None]:
        asked.append(frame)
        turn, lines = next(queue)
        return "\n".join(lines), (round(0.9 - 0.1 * turn, 1) if lines else None)

    monkeypatch.setattr(document_scanned, "_ocr", ocr)
    return asked


def test_three_pages_give_three_pages_of_text_and_their_lowest_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_inked(), _inked(), _inked()])
    _read_with(monkeypatch, [["zzuno", "linea dos"], ["zztres"], ["zzcuatro", "zzcinco", "zzseis"]])

    with document_scanned.ScannedPages(_blank_pdf(tmp_path / "tres.pdf", 3)) as scanned:
        assert len(scanned) == 3
        read = [scanned.read(index) for index in range(3)]

    assert read == [
        ("zzuno\nlinea dos", 0.9),
        ("zztres", 0.8),
        ("zzcuatro\nzzcinco\nzzseis", 0.7),
    ]


def test_the_total_is_told_before_the_first_page_is_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def render(_page: object, _dpi: int) -> np.ndarray:
        events.append("render")
        return _inked()

    monkeypatch.setattr(document_scanned, "_render_page", render)
    monkeypatch.setattr(document_extract, "_tell_parent", lambda _line: None)
    _read_with(monkeypatch, [["zzuno"]])

    document_extract._pdf_pages(
        _image_page_pdf(tmp_path / "una.pdf"),
        lambda done, total: events.append(f"progress {done} {total}"),
    )

    # The parent extends its time limit from the first report, so it comes first.
    assert events == ["progress 0 1", "render", "progress 1 1"]


def test_a_blank_page_is_empty_text_and_never_reaches_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_white(), _inked()])
    asked = _read_with(monkeypatch, [["zzcanaryzz"]])

    with document_scanned.ScannedPages(_blank_pdf(tmp_path / "dos.pdf", 2)) as scanned:
        pages = [scanned.read(index)[0] for index in range(2)]

    assert pages == ["", "zzcanaryzz"]
    assert len(asked) == 1


def test_a_read_with_no_text_on_any_page_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_inked(), _white()])
    _read_with(monkeypatch, [[]])

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_pages(_blank_pdf(tmp_path / "vacio.pdf", 2), lambda _d, _t: None)
    assert raised.value.reason == NO_TEXT


def test_a_really_blank_pdf_is_refused_without_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real renderer: a white page is uniform, so the OCR is never asked."""
    asked = _read_with(monkeypatch, [])

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_pages(_blank_pdf(tmp_path / "blanco.pdf", 2), lambda _d, _t: None)

    assert raised.value.reason == NO_TEXT
    assert asked == []


def test_a_file_pdfium_cannot_open_is_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "roto.pdf"
    path.write_bytes(b"%PDF-1.4\nzzcanaryzz, not a document\n")

    with pytest.raises(DocumentRefusedError) as raised, document_scanned.ScannedPages(path) as page:
        len(page)
    assert raised.value.reason == UNREADABLE


def test_a_page_is_rendered_at_the_dpi_asked_but_never_past_forty_megapixels() -> None:
    letter = document_scanned._scale_for(612.0, 792.0, 200)
    huge = document_scanned._scale_for(14_400.0, 14_400.0, 200)

    assert letter == pytest.approx(200 / 72)
    assert huge < 200 / 72
    assert 14_400.0 * huge * 14_400.0 * huge <= document_scanned.MAX_RENDER_PIXELS


def test_active_content_refuses_a_scanned_pdf_before_it_is_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(0, _launch_link())
    path = tmp_path / "enlace.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    def never(*_args: object, **_kwargs: object) -> np.ndarray:
        raise AssertionError("an active PDF is never rendered")

    monkeypatch.setattr(document_scanned, "_render_page", never)

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_pages(path, lambda _d, _t: None)
    assert raised.value.reason == ACTIVE


# --- a PDF is read page by page (Plan 0092 Task 5, ADR 0043 decision 1) --------------------------


def _image_page_pdf(path: Path) -> Path:
    """One page that is only a picture (ink on white), with no text layer."""
    frame = np.full((120, 160), 255, dtype=np.uint8)
    frame[30:60, 30:90] = 0
    Image.fromarray(frame).convert("RGB").save(path, "PDF")
    return path


def _mixed_pdf(directory: Path) -> Path:
    """Typed pages 1-3 (the bench guide), image-only pages 4-5, typed page 6 (the guide's first)."""
    writer = PdfWriter()
    writer.append(_GUIDE)
    writer.append(_image_page_pdf(directory / "escaneo-uno.pdf"))
    writer.append(_image_page_pdf(directory / "escaneo-dos.pdf"))
    writer.append(_GUIDE, pages=(0, 1))
    assert len(writer.pages) == 6
    path = directory / "mixto.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def test_a_mixed_pdf_reads_each_page_from_its_text_layer_or_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _read_with(monkeypatch, [["zzcuatro", "linea"], ["zzcinco"]])
    told: list[tuple[int, int]] = []

    pages = document_extract._pdf_pages(
        _mixed_pdf(tmp_path), lambda done, total: told.append((done, total))
    )

    assert len(pages) == 6
    assert "cada ocho horas" in pages[1][0]
    assert pages[3] == ("zzcuatro\nlinea", 0.9)
    assert pages[4] == ("zzcinco", 0.8)
    assert pages[5] == pages[0] != ("", None)
    assert len(asked) == 2  # only the two image-only pages reach the OCR
    # A text layer has no OCR confidence; the OCR's pages carry theirs.
    assert [confidence for _text, confidence in pages] == [None, None, None, 0.9, 0.8, None]
    # Progress after every page, typed or scanned.
    assert told[0] == (0, 6)
    assert told[1:] == [(done, 6) for done in range(1, 7)]


def test_the_child_says_when_it_reads_a_text_layer_and_when_it_hands_a_page_to_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parent budgets the text layers of all pages together from these two words."""
    _read_with(monkeypatch, [["zzcuatro"], ["zzcinco"]])
    told: list[str] = []
    monkeypatch.setattr(document_extract, "_tell_parent", told.append)

    document_extract._pdf_pages(_mixed_pdf(tmp_path), lambda _d, _t: None)

    # Pages 1-3 and 6 are typed; 4 and 5 are pictures: the OCR's pages are announced after "layer".
    assert told == ["layer"] * 3 + ["layer", "scan"] * 2 + ["layer"]


def test_a_blank_page_has_no_confidence_and_a_page_with_no_line_neither(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_white(), _inked(), _inked()])
    _read_with(monkeypatch, [[], ["zzcanaryzz"]])

    with document_scanned.ScannedPages(_blank_pdf(tmp_path / "tres.pdf", 3)) as scanned:
        read = [scanned.read(index) for index in range(3)]

    assert read == [("", None), ("", None), ("zzcanaryzz", 0.8)]


def test_a_pdf_over_one_thousand_pages_is_refused_before_any_page_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendered = _feed(monkeypatch, [])
    told: list[tuple[int, int]] = []

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_pages(
            _blank_pdf(tmp_path / "mil-uno.pdf", 1001), lambda d, t: told.append((d, t))
        )

    assert raised.value.reason == _TOO_MANY == TOO_MANY_PAGES
    assert rendered == []
    assert told == []


def test_a_text_pdf_is_never_rendered_nor_read_by_the_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a page with a text layer is not rendered")

    monkeypatch.setattr(document_scanned, "_render_page", never)
    monkeypatch.setattr(document_scanned, "_ocr", never)

    pages = document_extract._pdf_pages(_GUIDE, lambda _d, _t: None)

    assert len(pages) == 3


# --- Final review F5: a scan whose text layer is only a stamp goes to the OCR -------------------

_PAGE_W = 595
_PAGE_H = 842
_SMALL = 100  # a 100 x 100 point picture: about 2 % of the page


def _stamped_pdf(path: Path, *pages: tuple[str, int]) -> Path:
    """A PDF whose pages are ``(text layer, side of a square picture in points)``.

    A side of the page's height (842) draws the picture over the whole page (a scan); 0 draws
    none. The picture is a 1 x 1 gray pixel scaled to its square; the text is a Helvetica line.
    """
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    objects.append(
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream"
    )  # object 4, shared by the pages
    kids: list[str] = []
    for text, side in pages:
        number = len(objects) + 1
        kids.append(f"{number} 0 R")
        drawing = f"q {side} 0 0 {side} 0 0 cm /Im0 Do Q " if side else ""
        content = f"{drawing}BT /F1 9 Tf 1 0 0 1 40 20 Tm ({text}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W} {_PAGE_H}] "
            f"/Contents {number + 1} 0 R /Resources << /Font << /F1 3 0 R >> "
            f"/XObject << /Im0 4 0 R >> >> >>".encode()
        )
        objects.append(
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
        )
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(bytes(out))
    return path


def test_a_scan_whose_text_layer_is_only_a_stamp_is_read_by_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamps = [(f"Pag. {n} de 4", _PAGE_H) for n in range(1, 5)]
    _feed(monkeypatch, [_inked()] * 4)
    asked = _read_with(monkeypatch, [[f"zzescaneo {n}", "linea dos"] for n in range(1, 5)])
    told: list[str] = []
    monkeypatch.setattr(document_extract, "_tell_parent", told.append)

    pages = document_extract._pdf_pages(
        _stamped_pdf(tmp_path / "sello.pdf", *stamps), lambda _d, _t: None
    )

    assert len(asked) == 4
    assert [text for text, _confidence in pages] == [
        f"zzescaneo {n}\nlinea dos" for n in range(1, 5)
    ]
    assert [confidence for _text, confidence in pages] == [0.9, 0.8, 0.7, 0.6]
    assert told == ["layer", "scan"] * 4  # the page says scan before the OCR, like any scan


def test_a_stamp_over_a_scan_that_the_ocr_cannot_read_keeps_the_layer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_inked()])
    _read_with(monkeypatch, [[]])

    pages = document_extract._pdf_pages(
        _stamped_pdf(tmp_path / "sello.pdf", ("Pag. 1 de 1", _PAGE_H)), lambda _d, _t: None
    )

    assert pages == [("Pag. 1 de 1", None)]


@pytest.mark.parametrize(
    "layer, side",
    [
        ("Fin del capitulo", 0),  # short text, no picture
        ("Pag. 3 de 9", _SMALL),  # short text, a small picture (a logo)
        ("Un texto largo de verdad que ocupa la hoja entera de este canario", _PAGE_H),  # a layer
    ],
)
def test_a_page_with_real_text_or_no_big_picture_keeps_its_text_layer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer: str, side: int
) -> None:
    assert side in (0, _SMALL) or len(layer) >= document_extract.STUB_LAYER_CHARS

    def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("this page keeps its text layer")

    monkeypatch.setattr(document_scanned, "_render_page", never)
    monkeypatch.setattr(document_scanned, "_ocr", never)

    pages = document_extract._pdf_pages(
        _stamped_pdf(tmp_path / "hoja.pdf", (layer, side)), lambda _d, _t: None
    )

    assert pages == [(layer, None)]


# --- a range of pages (Plan 0093 Task 4, ADR 0043 decision 8) --------------------------------


@pytest.mark.parametrize(
    "first, count, total, expected",
    [
        (0, 10, 25, range(0, 10)),
        (10, 10, 25, range(10, 20)),
        (20, 10, 25, range(20, 25)),  # clipped at the last page
        (24, 1, 25, range(24, 25)),
        (25, 10, 25, range(0)),  # exactly past the end: nothing, no error
        (90, 10, 25, range(0)),  # far past the end
        (0, 5, 0, range(0)),
    ],
)
def test_a_range_of_pages_is_clipped_at_the_last_page_and_empty_past_it(
    first: int, count: int, total: int, expected: range
) -> None:
    assert document_scanned.page_range(first, count, total) == expected


@pytest.mark.parametrize("first, count", [(-1, 10), (0, 0), (0, -3)])
def test_a_range_that_starts_below_zero_or_counts_nothing_is_a_programming_error(
    first: int, count: int
) -> None:
    with pytest.raises(ValueError, match="range"):
        document_scanned.page_range(first, count, 10)


def _read_range(
    path: Path, first: int, count: int
) -> tuple[list[tuple[int, tuple[str, float | None], bool]], list[tuple[int, int]]]:
    """The units a range emits (index, page, went to the OCR) and the progress it tells."""
    emitted: list[tuple[int, tuple[str, float | None], bool]] = []
    told: list[tuple[int, int]] = []
    document_extract._pdf_range(
        path,
        first,
        count,
        lambda done, total: told.append((done, total)),
        lambda index, page, ocr: emitted.append((index, page, ocr)),
    )
    return emitted, told


def test_a_range_reads_only_its_pages_from_their_text_layer_or_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages 3-5 of the mixed PDF: one typed page, then the two pictures."""
    asked = _read_with(monkeypatch, [["zzcuatro", "linea"], ["zzcinco"]])
    spoken: list[str] = []
    monkeypatch.setattr(document_extract, "_tell_parent", spoken.append)

    emitted, told = _read_range(_mixed_pdf(tmp_path), 2, 3)
    heard = list(spoken)

    assert [(index, ocr) for index, _page, ocr in emitted] == [(2, False), (3, True), (4, True)]
    third_page = document_extract._pdf_pages(_GUIDE, lambda _d, _t: None)[2]
    assert emitted[0][1] == third_page
    assert emitted[0][1][1] is None  # a text layer has no OCR score
    assert emitted[1][1] == ("zzcuatro\nlinea", 0.9)
    assert emitted[2][1] == ("zzcinco", 0.8)
    assert len(asked) == 2  # pages 1, 2 and 6 never reach the renderer nor the OCR
    # The total first, then a report after each page of the range, by its absolute number.
    assert told == [(0, 6), (3, 6), (4, 6), (5, 6)]
    assert heard == ["layer", "layer", "scan", "layer", "scan"]


def test_a_range_past_the_last_page_emits_nothing_and_still_tells_the_total(
    tmp_path: Path,
) -> None:
    emitted, told = _read_range(_mixed_pdf(tmp_path), 6, 10)

    assert emitted == []
    assert told == [(0, 6)]


def test_a_range_clipped_at_the_end_emits_the_pages_that_exist(tmp_path: Path) -> None:
    emitted, told = _read_range(_GUIDE, 1, 50)

    assert [index for index, _page, _ocr in emitted] == [1, 2]
    assert told == [(0, 3), (2, 3), (3, 3)]


def test_a_range_of_blank_pages_is_not_refused_as_having_no_text(tmp_path: Path) -> None:
    """Whether the whole document has text is the worker's verdict, from every unit it staged."""
    emitted, _told = _read_range(_blank_pdf(tmp_path / "blanco.pdf", 4), 0, 2)

    assert [(index, page) for index, page, _ocr in emitted] == [
        (0, ("", None)),
        (1, ("", None)),
    ]


def test_a_range_keeps_every_check_the_whole_reading_has(tmp_path: Path) -> None:
    told: list[tuple[int, int]] = []
    too_many = _blank_pdf(tmp_path / "mil-uno.pdf", 1001)

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_range(too_many, 0, 10, lambda d, t: told.append((d, t)), _never_emit)

    assert raised.value.reason == TOO_MANY_PAGES
    assert told == []


def test_a_range_of_a_pdf_with_a_launch_link_is_refused_before_any_page(tmp_path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(0, _launch_link())
    path = tmp_path / "enlace.pdf"
    with path.open("wb") as handle:
        writer.write(handle)

    with pytest.raises(DocumentRefusedError) as raised:
        document_extract._pdf_range(path, 0, 10, lambda _d, _t: None, _never_emit)

    assert raised.value.reason == ACTIVE


def _never_emit(_index: int, _page: tuple[str, float | None], _ocr: bool) -> None:
    raise AssertionError("no unit is emitted")


# --- the child's arguments, with and without a range ----------------------------------------


def test_the_child_reads_a_range_from_its_command_line() -> None:
    arguments = document_extract._child_arguments(
        ["--format", "pdf", "--token", "zz", "--first", "30", "--count", "10", "cuaderno.pdf"]
    )

    assert arguments is not None
    assert (arguments.stored, arguments.token, arguments.file) == ("pdf", "zz", "cuaderno.pdf")
    assert arguments.unit_range == (30, 10)
    assert arguments.memory_mb == 0


def test_the_child_reads_a_range_together_with_its_memory_cap() -> None:
    arguments = document_extract._child_arguments(
        [
            "--format",
            "pdf",
            "--token",
            "zz",
            "--memory-mb",
            "1500",
            "--first",
            "0",
            "--count",
            "10",
            "cuaderno.pdf",
        ]
    )

    assert arguments is not None
    assert (arguments.memory_mb, arguments.unit_range) == (1500, (0, 10))


def test_a_whole_file_command_line_has_no_range() -> None:
    arguments = document_extract._child_arguments(
        ["--format", "pdf", "--token", "zz", "--memory-mb", "1500", "cuaderno.pdf"]
    )

    assert arguments is not None
    assert (arguments.memory_mb, arguments.unit_range) == (1500, None)


@pytest.mark.parametrize(
    "options",
    [
        ["--first", "3", "cuaderno.pdf"],  # a start with no count
        ["--count", "3", "cuaderno.pdf"],
        ["--first", "x", "--count", "3", "cuaderno.pdf"],
        ["--first", "-1", "--count", "3", "cuaderno.pdf"],
        ["--first", "0", "--count", "0", "cuaderno.pdf"],
        ["--first", "0", "--count", "²", "cuaderno.pdf"],  # a digit int() cannot read
        ["--count", "3", "--first", "0", "cuaderno.pdf"],  # out of order
        ["--first", "0", "--count", "3", "--memory-mb", "9", "cuaderno.pdf"],
    ],
)
def test_a_malformed_range_on_the_command_line_ends_the_child(options: list[str]) -> None:
    assert document_extract._child_arguments(["--format", "pdf", "--token", "zz", *options]) is None


# --- below normal priority, off Windows by the child itself ---------------------------------


def test_off_windows_the_child_lowers_its_own_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    import os  # noqa: PLC0415 - only this test patches it

    raised_by: list[int] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "nice", raised_by.append, raising=False)  # absent on Windows

    document_extract._lower_priority()

    assert raised_by == [document_extract._NICE_INCREMENT]
    assert raised_by[0] > 0


def test_on_windows_the_parent_sets_the_priority_class_and_the_child_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os  # noqa: PLC0415 - only this test patches it

    def never(_increment: int) -> int:
        raise AssertionError("the child never calls nice on Windows")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "nice", never, raising=False)

    document_extract._lower_priority()
