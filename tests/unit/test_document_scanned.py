"""Plan 0091 Task 6: a scanned PDF's text, with a fake renderer and a fake OCR.

The PDFs are blank pages written by pypdf (their pages are real, so ``pypdfium2`` opens them);
the rendering and the reading are replaced where a test needs a page with ink or a line of text.
"""

from __future__ import annotations

from pathlib import Path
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


def test_three_pages_give_three_pages_of_text_and_their_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_inked(), _inked(), _inked()])
    _read_with(monkeypatch, [["zzuno", "linea dos"], ["zztres"], ["zzcuatro", "zzcinco", "zzseis"]])
    told: list[tuple[int, int]] = []

    pages = document_scanned.scanned_pages(
        _blank_pdf(tmp_path / "tres.pdf", 3),
        progress=lambda done, total: told.append((done, total)),
    )

    assert pages == ("zzuno\nlinea dos", "zztres", "zzcuatro\nzzcinco\nzzseis")
    assert told == [(0, 3), (1, 3), (2, 3), (3, 3)]


def test_the_total_is_told_before_the_first_page_is_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def render(_page: object, _dpi: int) -> np.ndarray:
        events.append("render")
        return _inked()

    monkeypatch.setattr(document_scanned, "_render_page", render)
    _read_with(monkeypatch, [["zzuno"]])

    document_scanned.scanned_pages(
        _blank_pdf(tmp_path / "una.pdf", 1),
        progress=lambda done, total: events.append(f"progress {done} {total}"),
    )

    # The parent extends its time limit from the first report, so it comes first.
    assert events == ["progress 0 1", "render", "progress 1 1"]


def test_a_pdf_over_the_page_cap_is_refused_before_any_page_is_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendered = _feed(monkeypatch, [])
    told: list[tuple[int, int]] = []

    with pytest.raises(DocumentRefusedError) as raised:
        document_scanned.scanned_pages(
            _blank_pdf(tmp_path / "mil-uno.pdf", 1001),
            progress=lambda done, total: told.append((done, total)),
        )

    assert raised.value.reason == _TOO_MANY == TOO_MANY_PAGES
    assert rendered == []
    assert told == []


def test_a_blank_page_is_empty_text_and_never_reaches_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_white(), _inked()])
    asked = _read_with(monkeypatch, [["zzcanaryzz"]])

    pages = document_scanned.scanned_pages(
        _blank_pdf(tmp_path / "dos.pdf", 2), progress=lambda _d, _t: None
    )

    assert pages == ("", "zzcanaryzz")
    assert len(asked) == 1


def test_a_read_with_no_text_on_any_page_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _feed(monkeypatch, [_inked(), _white()])
    _read_with(monkeypatch, [[]])

    with pytest.raises(DocumentRefusedError) as raised:
        document_scanned.scanned_pages(
            _blank_pdf(tmp_path / "vacio.pdf", 2), progress=lambda _d, _t: None
        )
    assert raised.value.reason == NO_TEXT


def test_a_really_blank_pdf_is_refused_without_the_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real renderer: a white page is uniform, so the OCR is never asked."""
    asked = _read_with(monkeypatch, [])

    with pytest.raises(DocumentRefusedError) as raised:
        document_scanned.scanned_pages(
            _blank_pdf(tmp_path / "blanco.pdf", 2), progress=lambda _d, _t: None
        )

    assert raised.value.reason == NO_TEXT
    assert asked == []


def test_a_file_pdfium_cannot_open_is_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "roto.pdf"
    path.write_bytes(b"%PDF-1.4\nzzcanaryzz, not a document\n")

    with pytest.raises(DocumentRefusedError) as raised:
        document_scanned.scanned_pages(path, progress=lambda _d, _t: None)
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
    from pypdf.annotations import Link  # noqa: PLC0415 - only this test builds a link

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(0, Link(rect=(10, 10, 100, 40), url="http://zz.invalid/x"))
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

    assert raised.value.reason == TOO_MANY_PAGES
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
