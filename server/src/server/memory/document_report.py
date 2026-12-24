"""What a document load found, shown before the owner's «SI» (Plan 0092 Task 11, ADR 0043).

``prepare_document`` cuts an extracted text into sections, drops every section the secret detector
flags, alone or across a cut with its neighbour (a code never enters; the rest of the document
does, decision 3, D-13), refuses the document if a code still shows in the text that is left, and
counts what the reading did: pages read by the text layer, by the OCR, empty and doubtful, the
repeated header and footer lines removed, the sections dropped and the seconds taken.
``report_lines`` words those counts as closed phrases. Counts and seconds only: never a text, a
section or a title. Pure, but for the clock.

A section is checked as its heading path and its body together, and each cut is checked with the
two sections around it, joined by a space and by a line break. The raw text is checked too: for a
PDF, the raw pages none of whose sections was dropped (the residual is a label removed on the same
page as a dropped section, when the label is not repeated on any untouched page); for any other
format, only when nothing was dropped. Next to a section that holds a code alone, only its closing (or opening)
sentence is joined with the neighbour; the residual is a secret word more than one sentence before
a value that starts the next section, which this deterministic guard does not see. A value
introduced without its own secret word («y la del router es la siguiente.» | «Zorro4821») is not
caught, cut or whole: the detector needs the secret word within eight words of the value.

A recording's sections are short, so a code said with its label and repeated bare a little later
would sit in a section with nothing to flag it: there, every section within ``SECTION_MAX_CHARS``
characters of a flagged one is dropped too (a repeat farther away stays, as before).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import accumulate
import re
import time
from typing import TYPE_CHECKING, Final

from server.memory.document_clean import clean_document
from server.memory.document_extract import DOUBTFUL_OCR_BELOW, MINUTES, DocumentRefusedError
from server.memory.document_gate import EMPTY, NO_TEXT, NO_TEXT_IN_IMAGE
from server.memory.document_secrets import flags_secret, flags_secret_joined
from server.memory.document_sections import SECTION_MAX_CHARS, cut_sections

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from server.memory.document_clean import CleanedDocument
    from server.memory.document_extract import ExtractedText
    from server.memory.document_store import NewSection

__all__ = [
    "BOUNDARY_CHARS",
    "HOLDS_A_CODE",
    "NEAR_DUPLICATE_AT",
    "IngestionReport",
    "NearDuplicate",
    "closest_source",
    "near_duplicate_line",
    "prepare_document",
    "report_lines",
    "shingles",
]

#: The refusal of a document that holds a code and has no section left to keep, or whose kept
#: text still holds one (also the admin audit's ``secret`` and the alta's ``holds_a_code``).
HOLDS_A_CODE: Final = "Este documento tiene una clave o un código; no lo guardo."
#: How many characters each side of a cut the boundary check reads (the detector looks eight words
#: ahead, far under this).
BOUNDARY_CHARS: Final = 200
_VIEW_JOIN: Final = "\n"
_SENTENCE_ENDS: Final = (".", "!", "?", "…", ";")
# A sentence ends at a full stop and its space, or at a line break (a heading has no full stop).
_SENTENCE_SPLIT: Final = re.compile(r"(?<=[.!?…;])\s+|\s*\n\s*")
_PDF: Final = "pdf"
_PAGED_FORMATS: Final = frozenset({_PDF, "image"})
# The refusal of a document with no section left, by format (the closed reasons of the gate).
_NO_TEXT_REASON: Final = {_PDF: NO_TEXT, "image": NO_TEXT_IN_IMAGE}
_PAGES_LINE: Final = "Páginas: {text} con texto, {ocr}, {empty}, {doubtful}."
_REPEATED_LINE: Final = "Líneas repetidas quitadas: {count}."
_NONE_DROPPED: Final = "No quité ninguna sección."
_ONE_DROPPED: Final = "Quité 1 sección porque tenía una clave o un código."
_MANY_DROPPED: Final = "Quité {count} secciones porque tenían una clave o un código."
_TIME_LINE: Final = "Lectura: {seconds} s."
#: Words in one shingle of the near-duplicate comparison, and the share of two texts' shingles they
#: must have in common (the Jaccard index) to be called near-duplicates. A starting value, measured
#: on invented canaries of 40 sentences (Plan 0093 Task 7): a sentence changed 0.97, five replaced
#: 0.85, ten replaced 0.72; a template with half its text other 0.45; unrelated prose 0.18 (a tiny
#: vocabulary). So 0.8 calls a text with up to about a sixth changed a version of the stored one.
SHINGLE_WORDS: Final = 4
NEAR_DUPLICATE_AT: Final = 0.8
_WORD: Final = re.compile(r"\w+")
_NO_NEAR_DUPLICATE: Final = "No se parece a ningún documento guardado."
_NEAR_DUPLICATE: Final = "Texto casi igual al de [{source_id}]: {percent} % coincide."


@dataclass(frozen=True)
class IngestionReport:
    """What one document's reading found; counts and seconds, never a text.

    Attributes:
        has_pages: Whether the format has real pages (a PDF, a photograph).
        pages_text_layer: Pages with text that no OCR read.
        pages_ocr: Pages the OCR read (with text).
        pages_empty: Pages with no text.
        pages_doubtful: OCR pages whose lowest line score is under ``DOUBTFUL_OCR_BELOW``.
        repeated_lines: Header and footer lines the cleaning removed.
        sections_dropped: Sections not kept because they held a code, a key or an account number
            (in a recording, also the sections near one).
        seconds: Time from the start of the reading to the end of the cutting.
    """

    has_pages: bool
    pages_text_layer: int
    pages_ocr: int
    pages_empty: int
    pages_doubtful: int
    repeated_lines: int
    sections_dropped: int
    seconds: float


def _count_pages(text: ExtractedText, cleaned: CleanedDocument) -> tuple[int, int, int, int]:
    """``(text layer, OCR, empty, doubtful)`` page counts of *text*.

    A page is empty when it has no text once the cleaning removed the lines it repeats.
    """
    layer = ocr = empty = doubtful = 0
    for page, confidence in zip(cleaned.pages, text.confidences, strict=True):
        if not page.strip():
            empty += 1
        elif confidence is None:
            layer += 1
        else:
            ocr += 1
            doubtful += confidence < DOUBTFUL_OCR_BELOW
    return layer, ocr, empty, doubtful


def _view(section: NewSection) -> str:
    """What a section says: its heading path, then its body (a code can sit in either)."""
    return f"{section.heading}{_VIEW_JOIN}{section.body}" if section.heading else section.body


def _mid_cut(view: str) -> bool:
    """Whether *view* stops where no sentence ends: the cutter split a run-on sentence there."""
    return not view.rstrip().endswith(_SENTENCE_ENDS)


def _last_sentence(view: str) -> str:
    """The closing sentence of *view* (it keeps its own full stop), at most ``BOUNDARY_CHARS``."""
    return _SENTENCE_SPLIT.split(view.rstrip())[-1][-BOUNDARY_CHARS:]


def _first_sentence(view: str) -> str:
    """The opening sentence of *view*, at most ``BOUNDARY_CHARS``."""
    return _SENTENCE_SPLIT.split(view.lstrip(), maxsplit=1)[0][:BOUNDARY_CHARS]


def _carries_over(before: str, after: str, *, left_alone: bool) -> bool:
    """Whether the cut next to a section that flags alone carries a code into its neighbour.

    The flagged side's edge sentence flags by itself, so it cannot say whether the neighbour
    adds to it. Its words are trimmed from the far end, one at a time (the tokens after the first
    word, the first two...; or, for an opening sentence, before the last word...), until the rest
    no longer flags alone: if that rest flags once joined with the neighbour's edge, the neighbour
    holds the value of a secret word the sentence names (and the detector exposes no match spans).
    """
    tokens = (before if left_alone else after).split()
    for trimmed in range(len(tokens)):
        piece = " ".join(tokens[trimmed:] if left_alone else tokens[: len(tokens) - trimmed])
        if not flags_secret(piece) and flags_secret_joined(
            [piece, after] if left_alone else [before, piece]
        ):
            return True
    return False


def _cut_carries_a_code(left: str, right: str, *, left_alone: bool, right_alone: bool) -> bool:
    """Whether the cut between *left* and *right* carries a code, when not both flag alone.

    With neither side flagging alone the full edge windows are joined; when one does, the window
    is narrowed to its edge sentence and counts only if ``_carries_over`` (or the left side was cut
    mid-sentence).
    """
    before, after = left[-BOUNDARY_CHARS:], right[:BOUNDARY_CHARS]
    if left_alone:
        before = _last_sentence(left)
    elif right_alone:
        after = _first_sentence(right)
    crosses = (
        not (left_alone or right_alone)
        or _mid_cut(left)
        or _carries_over(before, after, left_alone=left_alone)
    )
    return crosses and flags_secret_joined([before, after])


def _flagged(sections: Sequence[NewSection]) -> set[int]:
    """The indexes of the sections to drop: each that holds a code, and both sides of a boundary.

    A code written across a cut («…la clave del wifi es» | «Zorro4821…») shows in neither section
    alone but in the tail of one joined with the head of the next; when that window flags, both are
    dropped. When one side already flags alone, the whole window would flag because of that side's
    own code, so the window is narrowed to the flagged side's closing sentence (or opening
    sentence) and the other side's edge, and the neighbour is dropped only if the cut carries a
    code across: the narrowed window flags and some trimmed piece of the edge sentence, which
    flags only once joined with the neighbour (``_carries_over``: it names a secret whose value
    starts the next section), or the first section was cut mid-sentence (a cut through an IBAN's
    groups, or a flagged note with no full stop).
    A heading shared by several sections is part of each one's view, so a code in it drops all.
    The neighbour on the right is read both as its view and as its body alone: its heading path
    stands between the label and the value in the first reading and can push the value past the
    detector's eight words; the second reading is what the raw text says.
    """
    views = [_view(section) for section in sections]
    alone = {i for i, view in enumerate(views) if flags_secret(view)}
    dropped = set(alone)
    for i in range(len(views) - 1):
        if i in alone and i + 1 in alone:
            continue
        if any(
            _cut_carries_a_code(views[i], right, left_alone=i in alone, right_alone=i + 1 in alone)
            for right in {views[i + 1], sections[i + 1].body}
        ):
            dropped |= {i, i + 1}
    return dropped


def _near(sections: Sequence[NewSection], flagged: set[int]) -> set[int]:
    """The sections within ``SECTION_MAX_CHARS`` characters of a *flagged* one, those included.

    The distance is the text between the two, on either side, the sections read one after the
    other: what a single section of that size held together with the code.
    """
    ends = list(accumulate(len(section.body) + 1 for section in sections))
    spans = [(end - len(s.body) - 1, end - 1) for s, end in zip(sections, ends, strict=True)]
    return {
        i
        for i, (start, end) in enumerate(spans)
        if any(max(start - spans[j][1], spans[j][0] - end) <= SECTION_MAX_CHARS for j in flagged)
    }


def _raw_text_flags(text: ExtractedText, touched: set[int | None], *, dropped: bool) -> bool:
    """Whether the raw, uncleaned text still holds a code the section checks did not drop.

    A PDF's cleaning can remove a label («Clave de acceso:» as a running header) from the value
    under it, so the pages none of whose sections was dropped (*touched* holds the pages of the
    dropped ones) are checked raw. Any other format is checked raw only when nothing was dropped.
    """
    if text.format == _PDF:
        return flags_secret_joined(
            [p for n, p in enumerate(text.pages, start=1) if n not in touched]
        )
    return not dropped and flags_secret_joined(text.pages)


def prepare_document(
    text: ExtractedText, *, started_at: float
) -> tuple[list[NewSection], IngestionReport]:
    """Cut *text* into sections, drop the flagged ones and report what the reading found.

    Args:
        text: The extracted text.
        started_at: ``time.monotonic()`` taken before the extraction, so the seconds include it.

    Returns:
        The kept sections, renumbered from 0, and the report.

    Raises:
        DocumentRefusedError: If the document has more sections than its format allows, or if a
            code is left after the drops (or every section was dropped): ``HOLDS_A_CODE``; or if
            no section is left at all: the gate's reason for a document with no text.
    """
    cut = cut_sections(text, max_chars=SECTION_MAX_CHARS)
    dropped = _flagged(cut)
    if text.format in MINUTES:
        dropped = _near(cut, dropped)
    kept = [section for i, section in enumerate(cut) if i not in dropped]
    # Fail closed: a code the section and boundary checks missed refuses the document, and so does
    # the raw text (the cleaning can remove a label from its value).
    if (
        (dropped and not kept)
        or flags_secret_joined([_view(section) for section in kept])
        or _raw_text_flags(text, {cut[i].page_from for i in dropped}, dropped=bool(dropped))
    ):
        raise DocumentRefusedError(HOLDS_A_CODE)
    if not kept:  # nothing was dropped for a code, so there was no text to keep
        raise DocumentRefusedError(_NO_TEXT_REASON.get(text.format, EMPTY))
    cleaned = clean_document(text)
    layer, ocr, empty, doubtful = _count_pages(text, cleaned)
    report = IngestionReport(
        has_pages=text.format in _PAGED_FORMATS,
        pages_text_layer=layer,
        pages_ocr=ocr,
        pages_empty=empty,
        pages_doubtful=doubtful,
        repeated_lines=cleaned.dropped_lines,
        sections_dropped=len(dropped),
        seconds=time.monotonic() - started_at,
    )
    return [replace(section, position=i) for i, section in enumerate(kept)], report


def _counted(count: int, one: str, many: str) -> str:
    """«1 vacía», «0 vacías», «3 vacías»: the number with the word that agrees with it."""
    return f"{count} {one if count == 1 else many}"


def _dropped_line(count: int) -> str:
    match count:
        case 0:
            return _NONE_DROPPED
        case 1:
            return _ONE_DROPPED
        case _:
            return _MANY_DROPPED.format(count=count)


def report_lines(report: IngestionReport, *, with_time: bool = True) -> list[str]:
    """The report as closed Spanish phrases (neutral tuteo), one per line.

    Args:
        report: What the reading found.
        with_time: Whether to end with the seconds of the reading (the review of a queued job
            leaves them out: its pages were read days ago, and the cut here takes none).

    Returns:
        The pages line (only for a format with pages), the repeated lines, the dropped sections
        and the time; none of them holds a text.
    """
    lines: list[str] = []
    if report.has_pages:
        lines.append(
            _PAGES_LINE.format(
                text=report.pages_text_layer,
                ocr=_counted(report.pages_ocr, "leída por OCR", "leídas por OCR"),
                empty=_counted(report.pages_empty, "vacía", "vacías"),
                doubtful=_counted(report.pages_doubtful, "dudosa", "dudosas"),
            )
        )
    lines.append(_REPEATED_LINE.format(count=report.repeated_lines))
    lines.append(_dropped_line(report.sections_dropped))
    if with_time:
        lines.append(_TIME_LINE.format(seconds=round(report.seconds)))
    return lines


@dataclass(frozen=True)
class NearDuplicate:
    """The stored source a text is close to: its id and how much of the text they share."""

    source_id: int
    percent: int


def shingles(pages: Sequence[str]) -> frozenset[int]:
    """The fingerprint of a text: its runs of ``SHINGLE_WORDS`` words, case and punctuation aside.

    The values are ``hash`` of the run, so they mean something only inside this process, which is
    where they are compared. A text with fewer words than one run has none.

    Args:
        pages: The text, a page or more.
    """
    words = _WORD.findall(" ".join(pages).casefold())
    return frozenset(
        hash(tuple(words[start : start + SHINGLE_WORDS]))
        for start in range(len(words) - SHINGLE_WORDS + 1)
    )


def closest_source(
    job: frozenset[int], stored: Mapping[int, frozenset[int]]
) -> NearDuplicate | None:
    """The stored source whose text shares at least ``NEAR_DUPLICATE_AT`` of its shingles with *job*.

    Args:
        job: The fingerprint of the job's text (``shingles``).
        stored: Each stored source's id and fingerprint.

    Returns:
        The closest one at or over the threshold, or ``None``; a text with no shingles has none.
    """
    best: NearDuplicate | None = None
    for source_id, other in stored.items():
        union = len(job | other)
        score = len(job & other) / union if union else 0.0
        if score >= NEAR_DUPLICATE_AT and (best is None or round(score * 100) > best.percent):
            best = NearDuplicate(source_id=source_id, percent=round(score * 100))
    return best


def near_duplicate_line(found: NearDuplicate | None) -> str:
    """The review's line about a near-duplicate: the source id and a percentage, never a text."""
    if found is None:
        return _NO_NEAR_DUPLICATE
    return _NEAR_DUPLICATE.format(source_id=found.source_id, percent=found.percent)
