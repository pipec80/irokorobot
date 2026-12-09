"""The gate every loaded file passes before a parser runs (Plan 0091 Task 3, ADR 0042 decisions 1-2).

Canary bytes only, written into a temporary folder; nothing here parses a file's content.
"""

from __future__ import annotations

import io
import struct
from typing import TYPE_CHECKING
import zipfile

import pytest
from server.memory import document_gate
from server.memory.document_gate import DocumentRefusedError, check_file, lane_of, rule_for
from server.memory.document_jobs import Lane

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

_MB = 1_000_000
_NOT_WHAT_IT_SAYS = "Ese archivo no es lo que dice su extensión; no lo abro."
_UNKNOWN = "Ese formato todavía no lo leo."
_HEIC = "Esa foto está en HEIC; guárdala como JPG y vuelve a intentarlo."
_WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


@pytest.mark.parametrize(
    "name, stored, max_bytes, child",
    [
        ("a.md", "md", 10 * _MB, False),
        ("a.TXT", "txt", 10 * _MB, False),
        ("a.csv", "csv", 10 * _MB, True),
        ("a.docx", "docx", 10 * _MB, True),
        ("a.xlsx", "xlsx", 10 * _MB, True),
        ("a.pdf", "pdf", 300 * _MB, True),
        ("a.jpg", "image", 20 * _MB, True),
        ("a.jpeg", "image", 20 * _MB, True),
        ("a.png", "image", 20 * _MB, True),
        ("a.mp3", "audio", 500 * _MB, True),
        ("a.m4a", "audio", 500 * _MB, True),
        ("a.ogg", "audio", 500 * _MB, True),
        ("a.opus", "audio", 500 * _MB, True),
        ("a.wav", "audio", 500 * _MB, True),
        ("a.mp4", "video", 500 * _MB, True),
        ("a.MOV", "video", 500 * _MB, True),
    ],
)
def test_each_extension_maps_to_its_rule(
    tmp_path: Path, name: str, stored: str, max_bytes: int, *, child: bool
) -> None:
    rule = rule_for(tmp_path / name)

    assert (rule.stored, rule.max_bytes, rule.child) == (stored, max_bytes, child)


def test_a_heic_photo_is_refused_with_its_own_reason(tmp_path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        rule_for(tmp_path / "foto.HEIC")
    assert raised.value.reason == _HEIC


@pytest.mark.parametrize("name", ["a.doc", "a.xls", "a.docm", "a.xlsm"])
def test_old_and_macro_enabled_office_files_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        rule_for(tmp_path / name)
    assert "macros" in raised.value.reason


@pytest.mark.parametrize("name", ["a.exe", "a.rtf", "a.heif", "sin-extension"])
def test_a_format_outside_the_table_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        rule_for(tmp_path / name)
    assert raised.value.reason == _UNKNOWN


def _office(path: Path, content_type: str, members: dict[str, bytes] | None = None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            f'<Types><Override PartName="/main.xml" ContentType="{content_type}"/></Types>',
        )
        for name, data in (members or {"word/document.xml": b"<w:document/>"}).items():
            archive.writestr(name, data)
    return path


def _checked(path: Path) -> None:
    check_file(path, rule_for(path))


def test_a_real_word_and_excel_zip_pass(tmp_path: Path) -> None:
    _checked(_office(tmp_path / "carta.docx", _WORD))
    _checked(_office(tmp_path / "cuentas.xlsx", _EXCEL))


@pytest.mark.parametrize(
    "name, content",
    [
        ("carta.docx", _PNG),
        ("foto.jpg", b"zzcanaryzz texto plano"),
        ("foto.png", _JPEG),
        ("foto.jpeg", b"MZ\x90\x00"),
        ("guia.pdf", b"PK\x03\x04"),
        ("tabla.csv", b"a;b\n\x00\x00\x00binario"),
    ],
)
def test_a_renamed_file_is_refused(tmp_path: Path, name: str, content: bytes) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_a_word_zip_named_as_excel_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_office(tmp_path / "cuentas.xlsx", _WORD))
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_a_macro_enabled_main_part_is_refused(tmp_path: Path) -> None:
    macro = "application/vnd.ms-word.document.macroEnabled.main+xml"
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_office(tmp_path / "carta.docx", macro))
    assert "macros" in raised.value.reason


def test_a_macro_part_is_refused(tmp_path: Path) -> None:
    members = {"word/document.xml": b"<w:document/>", "word/vbaProject.bin": b"\xd0\xcf\x11\xe0"}
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_office(tmp_path / "carta.docx", _WORD, members))
    assert "macros" in raised.value.reason


@pytest.mark.parametrize("member", ["../../evil.xml", "/etc/evil.xml", "C:/evil.xml", "a\\..\\b"])
def test_a_member_that_leaves_the_archive_is_refused(tmp_path: Path, member: str) -> None:
    members = {"word/document.xml": b"<w:document/>", member: b"x"}
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_office(tmp_path / "carta.docx", _WORD, members))
    assert raised.value.reason == document_gate.OFFICE_NOT_SAFE


def test_a_high_ratio_member_is_refused(tmp_path: Path) -> None:
    members = {"word/document.xml": b"\x00" * (5 * _MB)}
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_office(tmp_path / "carta.docx", _WORD, members))
    assert raised.value.reason == document_gate.OFFICE_NOT_SAFE


def test_a_member_that_declares_200_mb_is_refused_without_extracting(tmp_path: Path) -> None:
    path = _office(tmp_path / "carta.docx", _WORD)
    buffer = io.BytesIO(path.read_bytes())
    with zipfile.ZipFile(buffer, "a") as archive:
        info = zipfile.ZipInfo("word/media/big.bin")
        archive.writestr(info, b"x")
    data = bytearray(buffer.getvalue())
    # Rewrite the central directory's declared uncompressed size of the last member to 200 MB.
    entry = data.rfind(b"PK\x01\x02")
    data[entry + 24 : entry + 28] = (200 * _MB).to_bytes(4, "little")
    path.write_bytes(bytes(data))

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == document_gate.OFFICE_NOT_SAFE


def _damaged(path: Path, damage: str) -> Path:
    """A Word ZIP whose `[Content_Types].xml` claims encryption or carries a broken stream."""
    _office(path, _WORD)
    data = bytearray(path.read_bytes())
    local = data.find(b"PK\x03\x04")  # the content types are the first member
    if damage == "encrypted":
        data[local + 6] |= 0x01
        central = data.find(b"PK\x01\x02")
        data[central + 8] |= 0x01
    else:
        name_length = int.from_bytes(data[local + 26 : local + 28], "little")
        extra_length = int.from_bytes(data[local + 28 : local + 30], "little")
        start = local + 30 + name_length + extra_length
        data[start : start + 8] = b"\xff" * 8
    path.write_bytes(bytes(data))
    return path


@pytest.mark.parametrize("damage", ["encrypted", "broken_stream"])
def test_a_damaged_office_zip_is_refused_with_a_closed_reason(tmp_path: Path, damage: str) -> None:
    """Final review I1: a damaged download must never crash `docs add` with a traceback."""
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(_damaged(tmp_path / "carta.docx", damage))
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_the_gate_reads_the_same_content_types_entry_as_the_parser(tmp_path: Path) -> None:
    """Final review M6: with a duplicated name, zipfile's lookup (the parsers') takes the last."""
    path = tmp_path / "cuentas.xlsx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", f'<Types ContentType="{_EXCEL}"/>')
        archive.writestr("xl/workbook.xml", b"<workbook/>")
    with pytest.warns(UserWarning, match="Duplicate name"), zipfile.ZipFile(path, "a") as archive:
        archive.writestr("[Content_Types].xml", f'<Types ContentType="{_WORD}"/>')

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_a_corrupt_zip_is_not_what_it_says(tmp_path: Path) -> None:
    path = tmp_path / "carta.docx"
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 64)

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


@pytest.mark.parametrize(
    "name, cap_mb", [("a.docx", 10), ("a.jpg", 20), ("a.pdf", 300), ("a.mp3", 500)]
)
def test_a_file_over_its_cap_is_refused_without_being_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, cap_mb: int
) -> None:
    path = tmp_path / name
    with path.open("wb") as handle:
        handle.truncate(cap_mb * _MB + 1)

    def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("opened")

    monkeypatch.setattr(document_gate, "_head", never)
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == f"Ese archivo pasa de {cap_mb} MB; no lo leo."


def test_a_missing_file_says_it_is_not_found(tmp_path: Path) -> None:
    # Hardware, 2026-11-30: a CSV never saved read «No pude leer ese archivo».
    with pytest.raises(DocumentRefusedError) as raised:
        _checked(tmp_path / "nunca_guardado.csv")
    assert raised.value.reason == document_gate.NOT_FOUND
    assert raised.value.reason == "No encuentro ese archivo; revisa la ruta."
    assert document_gate.NOT_FOUND in document_gate.CLOSED_REASONS


def test_an_empty_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "vacio.jpg"
    path.write_bytes(b"")

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == "Ese archivo está vacío."


_PAD = b"\x00" * 32
_ID3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + _PAD
_MPEG_SYNC = b"\xff\xfb\x90\x64" + _PAD
_OGG = b"OggS" + _PAD
_WAVE = b"RIFF\x24\x00\x00\x00WAVEfmt " + _PAD
_ISO = b"\x00\x00\x00\x18ftypisom" + _PAD
_PLAYLIST = b"#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/seg0.ts\n"
_FILE_PLAYLIST = b"#EXTM3U\n#EXTINF:1,\nfile:other.wav\n"
_CONCAT = b"ffconcat version 1.0\nfile 'other.wav'\n"


@pytest.mark.parametrize(
    "name, content",
    [
        ("nota.mp3", _ID3),
        ("nota.mp3", _MPEG_SYNC),
        ("nota.ogg", _OGG),
        ("nota.opus", _OGG),
        ("nota.wav", _WAVE),
        ("nota.m4a", _ISO),
        ("clip.mp4", _ISO),
        ("clip.MOV", _ISO),
    ],
)
def test_a_media_file_with_the_magic_bytes_of_its_extension_passes(
    tmp_path: Path, name: str, content: bytes
) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    _checked(path)


@pytest.mark.parametrize(
    "name, content",
    [
        # H12: a playlist or a concat script named as audio would make FFmpeg follow it.
        ("nota.mp3", _PLAYLIST),
        ("nota.wav", _CONCAT),
        ("nota.m4a", _FILE_PLAYLIST),
        ("clip.mp4", _CONCAT),
        ("clip.mov", _PLAYLIST),
        ("nota.ogg", _PLAYLIST),
        ("nota.opus", _CONCAT),
        # Another container, or the right one with a wrong head.
        ("nota.ogg", _WAVE),
        ("nota.wav", _OGG),
        ("nota.mp3", _ISO),
        ("nota.m4a", _ID3),
        ("nota.wav", b"RIFF\x24\x00\x00\x00AVI LIST" + _PAD),
        ("nota.m4a", b"ftyp" + _PAD),
        ("clip.mov", b"\x00\x00\x00\x18moovisom" + _PAD),
        ("nota.mp3", b"\xff\xf1\x50\x80" + _PAD),  # ADTS AAC: sync bits, but no MPEG layer
        ("nota.mp3", b"\xff\xe9\x90\x64" + _PAD),  # a reserved MPEG version
        ("nota.wav", b"RI"),
    ],
)
def test_a_media_file_that_is_not_what_its_extension_says_is_refused(
    tmp_path: Path, name: str, content: bytes
) -> None:
    path = tmp_path / name
    path.write_bytes(content)

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)
    assert raised.value.reason == _NOT_WHAT_IT_SAYS


def test_every_media_extension_names_the_demuxer_that_reads_it() -> None:
    assert document_gate.MEDIA_CONTAINERS == {
        ".mp3": "mp3",
        ".ogg": "ogg",
        ".opus": "ogg",
        ".wav": "wav",
        ".m4a": "mov",
        ".mp4": "mov",
        ".mov": "mov",
    }


@pytest.mark.parametrize(
    "name, per_unit",
    [
        ("a.pdf", True),
        ("a.mp3", True),
        ("a.m4a", True),
        ("a.ogg", True),
        ("a.opus", True),
        ("a.wav", True),
        ("a.mp4", True),
        ("a.mov", True),
        ("a.docx", False),
        ("a.xlsx", False),
        ("a.csv", False),
        ("a.jpg", False),
        ("a.jpeg", False),
        ("a.png", False),
        ("a.md", False),
        ("a.txt", False),
    ],
)
def test_a_pdf_and_a_recording_are_followed_per_unit_the_rest_by_a_total_limit(
    tmp_path: Path, name: str, per_unit: bool
) -> None:
    """ADR 0043 decision 4 amends ADR 0042 decision 4: a deadline per page or minute."""
    assert rule_for(tmp_path / name).per_unit is per_unit


@pytest.mark.parametrize(
    "name, lane",
    [
        ("a.md", Lane.LIGHT),
        ("a.txt", Lane.LIGHT),
        ("a.csv", Lane.LIGHT),
        ("a.docx", Lane.LIGHT),
        ("a.xlsx", Lane.LIGHT),
        ("a.jpg", Lane.LIGHT),
        ("a.png", Lane.LIGHT),
        ("a.pdf", Lane.LIGHT),
        ("a.mp3", Lane.HEAVY),
        ("a.wav", Lane.HEAVY),
        ("a.mp4", Lane.HEAVY),
        ("a.mov", Lane.HEAVY),
    ],
)
def test_the_lane_follows_the_rule_alone_and_a_pdf_starts_light(
    tmp_path: Path, name: str, lane: Lane
) -> None:
    """A PDF that needs OCR is moved to the heavy lane by the worker, not decided here."""
    assert lane_of(rule_for(tmp_path / name)) is lane


def _utf8_flagged_zip_with_invalid_name(path: Path) -> Path:
    """A ZIP whose members claim UTF-8 names (general-purpose bit 11) and one name is not UTF-8."""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "x")
    data = bytearray(path.read_bytes())
    for signature, offset in ((b"PK", 6), (b"PK", 8)):
        at = data.find(signature)
        flags = struct.unpack_from("<H", data, at + offset)[0] | 0x800
        struct.pack_into("<H", data, at + offset, flags)
    name = b"[Content_Types].xml"
    at = data.find(name)
    while at != -1:
        data[at] = 0xFF  # not a UTF-8 start byte
        at = data.find(name, at + 1)
    path.write_bytes(bytes(data))
    return path


@pytest.mark.parametrize("name", ["hostil.docx", "hostil.xlsx"])
def test_a_member_name_that_is_not_utf8_is_the_closed_office_refusal(
    tmp_path: Path, name: str
) -> None:
    """The ZIP reader raises a ``UnicodeDecodeError``; the gate answers with a closed reason."""
    path = _utf8_flagged_zip_with_invalid_name(tmp_path / name)

    with pytest.raises(DocumentRefusedError) as raised:
        _checked(path)

    assert raised.value.reason == document_gate.OFFICE_NOT_SAFE
