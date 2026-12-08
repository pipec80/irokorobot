"""The long mixed canary corpus and its bench fixture (Plan 0092 Task 1, ADR 0043 decision 6).

No model, no database: the generator writes the invented documents into a temporary folder, and the
fixture's questions are checked against the ground truth it records, page by page.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Final
import zipfile

import pypdf
import pytest
from server.cognition.document_cues import classify_document_cue
from server.text_keys import normalize_spanish
import yaml

from scripts import make_document_corpus

pytestmark = pytest.mark.unit

_FIXTURE: Final = Path(__file__).parents[2] / "tests" / "evals" / "document_bench_v2.yaml"
_HALVES: Final = ("tune", "check")
# The questions each class must have in each half (ADR 0043 decision 6; v1's classes plus the new).
_MINIMUM_PER_HALF: Final = {
    "named_document": 6,
    "direct_meaning": 6,
    "wrong_document": 3,
    "common_word": 3,
    "nothing": 3,
    "general_knowledge": 3,
    "injected_instruction": 3,
    "expected_page": 3,
    "negation": 3,
    "exception": 3,
    "misheard": 3,
    "bilingual": 3,
    "outline": 3,
    "table_row": 3,
    "named_by_type_title": 3,
}
_NO_ANSWER: Final = ("wrong_document", "common_word", "nothing", "general_knowledge")
_NOT_A_CUE_TODAY: Final = ("outline",)
_VARIANT_KINDS: Final = ("misheard", "numbers", "no_accents")
_PAGED: Final = ".pdf"
_RUNNING: Final = "Clínica Canario — Confidencial — Pág. {page} de {total}"
_EXCEPTION_MARKERS: Final = ("excepto", "salvo")
_EXCEPTION_FROM_CHAR: Final = 220
_EXCEPTION_MAX_CHARS: Final = 400
_IBAN: Final = re.compile(r"\bES\d{2}(?: ?\d{4}){5}\b")
_ACCENTED: Final = re.compile(r"[áéíóúÁÉÍÓÚüÜ]")
_PDF_DOCUMENTS: Final = 4
_PDF_MIN_PAGES: Final = 100
_PDF_MAX_PAGES: Final = 200
_DISTRACTORS: Final = 20


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("corpus")
    make_document_corpus.generate_corpus(out, seed=1)
    return out


@pytest.fixture(scope="module")
def manifest(corpus: Path) -> dict[str, Any]:
    return json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def bench() -> dict[str, Any]:
    return yaml.safe_load(_FIXTURE.read_text(encoding="utf-8"))


def _folded_pages(manifest: dict[str, Any]) -> dict[str, dict[int, str]]:
    return {
        doc["id"]: {p["page"]: normalize_spanish(p["text"]) for p in doc["pages"]}
        for doc in manifest["documents"]
    }


def _hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_the_generator_is_deterministic(corpus: Path, tmp_path: Path) -> None:
    make_document_corpus.generate_corpus(tmp_path, seed=1)

    first, second = _hashes(corpus), _hashes(tmp_path)
    assert first == second
    assert len(first) > _DISTRACTORS + _PDF_DOCUMENTS


def test_the_corpus_has_the_four_long_pdfs_the_office_canaries_and_twenty_distractors(
    manifest: dict[str, Any],
) -> None:
    documents = manifest["documents"]

    long_pdfs = [d for d in documents if d["file"].endswith(_PAGED)]
    assert len(long_pdfs) == _PDF_DOCUMENTS
    assert all(_PDF_MIN_PAGES <= len(d["pages"]) <= _PDF_MAX_PAGES for d in long_pdfs)
    assert Counter(d["kind"] for d in documents) == {
        "manual": 2,
        "medical": 2,
        "office": 3,
        "voice": 1,
        "distractor": _DISTRACTORS,
    }
    assert {d["file"].rsplit(".", 1)[1] for d in documents if d["kind"] == "office"} == {
        "docx",
        "xlsx",
        "csv",
    }


def test_the_fixture_documents_are_the_corpus_documents(
    bench: dict[str, Any], manifest: dict[str, Any]
) -> None:
    keys = ("id", "file", "title", "level", "kind")
    wanted = [{k: d[k] for k in keys} for d in manifest["documents"]]

    assert bench["version"] == 2
    assert bench["documents"] == wanted


def test_the_pdfs_mix_typed_scanned_photographed_and_form_pages_with_the_layouts(
    manifest: dict[str, Any],
) -> None:
    pdfs = [d for d in manifest["documents"] if d["file"].endswith(_PAGED)]

    kinds = {p["kind"] for d in pdfs for p in d["pages"]}
    layouts = {p["layout"] for d in pdfs for p in d["pages"]}
    assert kinds == {"typed", "scan", "photo", "form"}
    assert {"single", "twocol", "table", "form"} <= layouts
    assert all(d["kind"] != "medical" or d["running"] == _RUNNING for d in pdfs)


def test_the_ids_are_unique_and_every_class_has_its_minimum_in_both_halves(
    bench: dict[str, Any],
) -> None:
    questions = bench["questions"]

    assert len({q["id"] for q in questions}) == len(questions)
    assert {q["klass"] for q in questions} == set(_MINIMUM_PER_HALF)
    counts = Counter((q["klass"], q["half"]) for q in questions)
    for klass, minimum in _MINIMUM_PER_HALF.items():
        for half in _HALVES:
            assert counts[klass, half] >= minimum, (klass, half)
    assert {q["half"] for q in questions} == set(_HALVES)
    assert len(questions) >= 110


def test_every_questions_expected_page_holds_its_answer_text(
    bench: dict[str, Any], manifest: dict[str, Any]
) -> None:
    folded = _folded_pages(manifest)
    paged = {d["id"] for d in manifest["documents"] if d["file"].endswith(_PAGED)}
    for question in bench["questions"]:
        assert bool(question["expect"]) != (question["klass"] in _NO_ANSWER), question["id"]
        assert question.get("falls_through", False) == (question["klass"] == "general_knowledge")
        for expected in question["expect"]:
            doc, holds = expected["doc"], normalize_spanish(expected["holds"])
            assert "|" not in expected["holds"], question["id"]
            if doc in paged:
                assert expected["page"] in folded[doc], question["id"]
                assert holds in folded[doc][expected["page"]], question["id"]
            else:
                assert "page" not in expected, question["id"]
                assert holds in " ".join(folded[doc].values()), question["id"]


def test_a_paged_answer_lives_on_one_page_only(
    bench: dict[str, Any], manifest: dict[str, Any]
) -> None:
    folded = _folded_pages(manifest)
    for question in bench["questions"]:
        if question["klass"] == "outline":
            continue  # a heading is repeated on its chapter's continuation pages
        for expected in question["expect"]:
            if "page" not in expected:
                continue
            holds = normalize_spanish(expected["holds"])
            pages = [n for n, text in folded[expected["doc"]].items() if holds in text]
            assert pages == [expected["page"]], (question["id"], pages)


def test_the_no_answer_classes_name_terms_the_document_never_says(
    bench: dict[str, Any], manifest: dict[str, Any]
) -> None:
    folded = _folded_pages(manifest)
    for question in bench["questions"]:
        if question["klass"] not in _NO_ANSWER:
            continue
        scope = list(folded) if question["absent_in"] == "all" else [question["absent_in"]]
        assert scope[0] in folded, question["id"]
        assert question["absent"], question["id"]
        for doc in scope:
            text = " ".join(folded[doc].values())
            for term in question["absent"]:
                assert normalize_spanish(term) not in text, (question["id"], doc, term)


def test_the_variants_are_speech_to_text_forms(bench: dict[str, Any]) -> None:
    seen: set[str] = set()
    for question in bench["questions"]:
        for variant in question.get("variants", []):
            kind, raw = variant["kind"], variant["raw"]
            seen.add(kind)
            assert kind in _VARIANT_KINDS, question["id"]
            assert raw, question["id"]
            assert raw != question["raw"], question["id"]
            match kind:
                case "no_accents":
                    assert not _ACCENTED.search(raw), question["id"]
                case "numbers":
                    assert re.search(r"\d", question["raw"]), question["id"]
                    assert not re.search(r"\d", raw), question["id"]
                case _:
                    assert normalize_spanish(raw) != normalize_spanish(question["raw"])
    assert seen == set(_VARIANT_KINDS)


def test_every_question_is_a_document_cue_except_the_outline_ones(bench: dict[str, Any]) -> None:
    for question in bench["questions"]:
        if question["klass"] in _NOT_A_CUE_TODAY:
            continue
        assert classify_document_cue(question["raw"]) is not None, question["id"]


def test_an_exception_canary_keeps_its_marker_after_the_220th_character(
    bench: dict[str, Any], manifest: dict[str, Any]
) -> None:
    pages = {(d["id"], p["page"]): p["text"] for d in manifest["documents"] for p in d["pages"]}
    for question in bench["questions"]:
        if question["klass"] != "exception":
            continue
        expected = question["expect"][0]
        text = pages[expected["doc"], expected["page"]]
        sentence = next(s for s in text.split("\n") if expected["holds"].lower() in s.lower())
        marker = min(sentence.lower().find(m) for m in _EXCEPTION_MARKERS if m in sentence.lower())
        assert marker > _EXCEPTION_FROM_CHAR, question["id"]
        assert len(sentence) <= _EXCEPTION_MAX_CHARS, question["id"]


def test_the_iban_page_holds_an_invented_iban_with_a_valid_mod_97_check(
    manifest: dict[str, Any],
) -> None:
    found = [
        _IBAN.search(p["text"])
        for d in manifest["documents"]
        for p in d["pages"]
        if "IBAN" in p["text"]
    ]

    assert len(found) == 1
    assert found[0] is not None
    iban = found[0].group().replace(" ", "")
    digits = "".join(str(int(c, 36)) for c in iban[4:] + iban[:4])
    assert int(digits) % 97 == 1


def test_the_pdfs_carry_a_text_layer_on_typed_pages_and_none_on_image_pages(
    corpus: Path, manifest: dict[str, Any], bench: dict[str, Any]
) -> None:
    wanted = {(e["doc"], e["page"]) for q in bench["questions"] for e in q["expect"] if "page" in e}
    for doc in manifest["documents"]:
        if not doc["file"].endswith(_PAGED):
            continue
        reader = pypdf.PdfReader(corpus / doc["file"])
        assert len(reader.pages) == len(doc["pages"])
        for page in doc["pages"]:
            image_only = page["kind"] != "typed"
            if not image_only and (doc["id"], page["page"]) not in wanted:
                continue
            layer = " ".join((reader.pages[page["page"] - 1].extract_text() or "").split())
            if image_only:
                assert layer == "", (doc["id"], page["page"])
                continue
            assert normalize_spanish(page["text"]) in normalize_spanish(layer.replace("|", " "))
            if doc["running"]:
                total = len(doc["pages"])
                assert doc["running"].format(page=page["page"], total=total) in layer


def test_the_office_files_are_the_canaries_p2_needs(corpus: Path, manifest: dict[str, Any]) -> None:
    files = {d["id"]: corpus / d["file"] for d in manifest["documents"] if d["kind"] == "office"}
    names = {path.suffix: path for path in files.values()}

    with zipfile.ZipFile(names[".docx"]) as archive:
        assert "<w:vMerge" in archive.read("word/document.xml").decode("utf-8")
    sheet = _first_sheet(names[".xlsx"])
    assert sheet.cell(1, 1).value
    assert sheet.cell(2, 1).value is None
    blank = [r for r in range(1, sheet.max_row + 1) if sheet.cell(r, 1).value is None]
    assert len(blank) >= 3
    first_line = names[".csv"].read_text(encoding="utf-8").splitlines()[0]
    assert first_line.count(",") == 0


def _first_sheet(path: Path) -> Any:
    import openpyxl  # noqa: PLC0415 - only this test reads a workbook

    return openpyxl.load_workbook(path).worksheets[0]


def test_the_voice_note_is_a_text_transcript_titled_as_the_whatsapp_audio(
    corpus: Path, manifest: dict[str, Any]
) -> None:
    voice = next(d for d in manifest["documents"] if d["kind"] == "voice")

    assert voice["title"] == "Audio de WhatsApp del taller"
    assert voice["file"].endswith(".txt")
    assert (corpus / voice["file"]).read_text(encoding="utf-8").strip()
