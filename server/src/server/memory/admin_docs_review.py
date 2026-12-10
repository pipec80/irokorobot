"""The review dialog of ``iroko-admin docs review``: what the owner is shown and asked.

Plan 0093 Task 7 (D-23, D-25, D-30, D-32, D-33). Pure of any write: it rebuilds a read job's text from
its staged units, runs ``prepare_document`` on it, shows the report, the preview and the
near-duplicate line, asks the version, title, level and date (suggested by ``document_titles``) and
plans the table of a batch (``--all``, ``--rereads``). The commands, the transactions, the audit rows
and the listings are in ``admin_docs_queue``. Every string that comes from a file passes
``document_titles.printable`` before it is printed (T2), and nothing here logs.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import time
from typing import TYPE_CHECKING, Final

from server.memory.admin_docs import LEVELS, PREVIEW_CHARS, ReadText, WriteText, preview_lines
from server.memory.document_extract import DocumentRefusedError, ExtractedText
from server.memory.document_gate import CLOSED_REASONS, UNREADABLE
from server.memory.document_jobs import (
    REFUSAL_REASONS,
    DocumentJob,
    JobState,
    extracted_from_units,
    staged_units,
)
from server.memory.document_report import (
    IngestionReport,
    NearDuplicate,
    closest_source,
    near_duplicate_line,
    prepare_document,
    report_lines,
    shingles,
)
from server.memory.document_store import (
    DocumentLevel,
    DocumentSource,
    NewSection,
    section_bodies_of,
)
from server.memory.document_titles import (
    MAX_TITLE,
    clean_title,
    fold,
    free_title,
    parse_date,
    printable,
    read_file_name,
    spanish_date,
    suggest_date,
    suggest_title,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date

__all__ = [
    "NAME_CHARS",
    "OTHER_REREAD",
    "AbandonedError",
    "Answers",
    "Reviewed",
    "Row",
    "answer_note",
    "candidate_for",
    "closed_reason",
    "decide",
    "plan_batch",
    "read_back",
    "row_line",
    "show",
    "stored_shingles",
    "taken_titles",
]

_TRIES: Final = 3
#: The most characters of a file name the owner is shown.
NAME_CHARS: Final = 80
#: Said when a second re-read of one stored document is approved (SEC-M4).
OTHER_REREAD: Final = "Ya hay otra relectura de ese documento esperando."
_REPLACE: Final = "reemplazar"
_KEEP_APART: Final = "guardar aparte"
_NO_DATE: Final = "sin fecha"
_KNOWN_REASONS: Final = REFUSAL_REASONS | CLOSED_REASONS
_TITLE_TAKEN: Final = "Ya tienes un documento con ese título; escribe otro."
_TITLE_EMPTY: Final = "El título no tiene nada que se pueda leer; escribe otro."
_TITLE_LONG: Final = f"El título tiene como máximo {MAX_TITLE} caracteres."
_BAD_LEVEL: Final = "El nivel es normal o sensitive."
_BAD_DATE: Final = "No entendí la fecha: escribe 3 de marzo de 2026, 03/03/2026 o «sin fecha»."
_BAD_VERSION: Final = "Responde reemplazar o guardar aparte."
_LEFT_OUT_REREAD: Final = OTHER_REREAD[0].lower() + OTHER_REREAD[1:].rstrip(".")
_LEFT_OUT_TAKEN: Final = "su título ya lo tiene otro documento"


class BadAnswerError(Exception):
    """An answer to a prompt that is not valid; its message is the closed line to print."""


class AbandonedError(Exception):
    """Three bad answers in a row: nothing is approved."""


@dataclass(frozen=True)
class Answers:
    """What the owner decided for one job; ``repr`` never shows the title."""

    title: str = field(repr=False)
    level: DocumentLevel
    day: date | None
    replaces: int | None = None


@dataclass(frozen=True)
class Reviewed:
    """A read job rebuilt for the owner: its text, kept sections and report (all personal)."""

    job: DocumentJob
    text: ExtractedText = field(repr=False)
    sections: list[NewSection] = field(repr=False)
    report: IngestionReport


# --- reading a job back ---------------------------------------------------------------------------


async def read_back(job: DocumentJob) -> Reviewed:
    """Cut the rebuilt text into sections and report it.

    Raises:
        DocumentRefusedError: If the text holds a code, or no section is left (``prepare_document``).
    """
    text = extracted_from_units(job.format, await staged_units(job.id))
    sections, report = prepare_document(text, started_at=time.monotonic())
    return Reviewed(job, text, sections, report)


def closed_reason(reason: str) -> str:
    """A refusal's reason, or the gate's «No pude leer ese archivo.» for any other text."""
    return reason if reason in _KNOWN_REASONS else UNREADABLE


def stricter(first: DocumentLevel, second: DocumentLevel) -> DocumentLevel:
    """The stricter of two levels: ``sensitive`` wins over ``normal`` (SEC-I1)."""
    return LEVELS["sensitive"] if "sensitive" in {first, second} else LEVELS["normal"]


async def stored_shingles(owner: int) -> dict[int, frozenset[int]]:
    """The fingerprint of the owner's stored sources' text, and of nobody else's (hashes only).

    Only the owner's own sources are compared (SEC-M5): the store filters by owner at the query,
    so another person's text is never read and a match can never name a source that is not the
    owner's.
    """
    bodies = await section_bodies_of(owner_entity_id=owner)
    return {source_id: shingles(texts) for source_id, texts in bodies.items()}


def taken_titles(
    stored: list[DocumentSource], jobs: list[DocumentJob], *, keep: int | None, job_id: int
) -> frozenset[str]:
    """The folded titles the owner may not use: the stored sources and the approved jobs.

    The one set of the planning, the questions and the write guard (T5): a source *keep* (the one a
    job replaces) and the job *job_id* itself are left out.
    """
    titles = [s.title for s in stored if s.id != keep]
    titles += [j.title for j in jobs if j.state is JobState.APPROVED and j.id != job_id and j.title]
    return frozenset(fold(title) for title in titles)


def candidate_for(
    reviewed: Reviewed, stored: list[DocumentSource], near: NearDuplicate | None
) -> DocumentSource | None:
    """The stored source this job may be a new version of: the same base name, else a near text."""
    name = reviewed.job.file_name or ""
    base = fold(read_file_name(name).base)
    by_name = next((s for s in stored if fold(s.title) == base), None)
    return by_name or next((s for s in stored if near and s.id == near.source_id), None)


# --- the review of one job ------------------------------------------------------------------------


def ask[T](read_text: ReadText, write_text: WriteText, prompt: str, parse: Callable[[str], T]) -> T:
    """Ask until *parse* accepts the answer; three bad answers abandon the review."""
    for _ in range(_TRIES):
        try:
            return parse(read_text(prompt))
        except BadAnswerError as bad:
            write_text(str(bad))
    raise AbandonedError


def _title_parser(suggested: str, taken: frozenset[str]) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        if not raw.strip():
            return suggested
        typed = clean_title(raw)
        if not typed:
            raise BadAnswerError(_TITLE_EMPTY)
        if len(typed) > MAX_TITLE:
            raise BadAnswerError(_TITLE_LONG)
        if fold(typed) in taken:
            raise BadAnswerError(_TITLE_TAKEN)
        return typed

    return parse


def _level_parser(suggested: DocumentLevel) -> Callable[[str], DocumentLevel]:
    def parse(raw: str) -> DocumentLevel:
        answer = raw.strip().lower()
        if not answer:
            return suggested
        if answer not in LEVELS:
            raise BadAnswerError(_BAD_LEVEL)
        return LEVELS[answer]

    return parse


def _date_parser(suggested: date | None) -> Callable[[str], date | None]:
    def parse(raw: str) -> date | None:
        answer = raw.strip()
        if not answer:
            return suggested
        if answer.lower() == _NO_DATE:
            return None
        if (typed := parse_date(answer)) is None:
            raise BadAnswerError(_BAD_DATE)
        return typed

    return parse


def _version_parser(raw: str) -> bool:
    """``True`` for «reemplazar», ``False`` for «guardar aparte»."""
    answer = " ".join(raw.lower().split())
    if answer not in {_REPLACE, _KEEP_APART}:
        raise BadAnswerError(_BAD_VERSION)
    return answer == _REPLACE


def answer_note(answers: Answers) -> str:
    """The closed word of an approval's audit row: it names the replaced source's id, nothing else."""
    return "approved" if answers.replaces is None else f"approved_replace:{answers.replaces}"


def show(
    reviewed: Reviewed, near: NearDuplicate | None, *, reread: bool, write_text: WriteText
) -> None:
    """Print the job, the report, the preview and the near-duplicate line (after the PIN)."""
    job = reviewed.job
    write_text(
        f"Trabajo [{job.id}]: {printable(job.file_name or '', NAME_CHARS)}, formato "
        f"{job.format}, {job.units_total} unidades."
    )
    for line in report_lines(reviewed.report, with_time=False):
        write_text(line)
    write_text(
        f"{len(reviewed.sections)} secciones, {sum(len(s.body) for s in reviewed.sections)} "
        "caracteres. Primeras líneas:"
    )
    for line in preview_lines(reviewed.sections):
        write_text(f"  {printable(line, PREVIEW_CHARS)}")
    if not reread:
        write_text(near_duplicate_line(near))


def decide(
    reviewed: Reviewed,
    stored: list[DocumentSource],
    jobs: list[DocumentJob],
    near: NearDuplicate | None,
    read_text: ReadText,
    write_text: WriteText,
) -> Answers:
    """Ask the owner what this job becomes: version, title, level and document date."""
    job = reviewed.job
    suggested_day = suggest_date(reviewed.text.pages)
    kept = next((s for s in stored if s.id == job.replaces_source_id), None)
    if kept is None and (candidate := candidate_for(reviewed, stored, near)) is not None:
        question = (
            f"¿Es una versión nueva de [{candidate.id}] "
            f"{printable(candidate.title, MAX_TITLE)}? ({_REPLACE} / {_KEEP_APART}): "
        )
        kept = candidate if ask(read_text, write_text, question, _version_parser) else None
    taken = taken_titles(stored, jobs, keep=None, job_id=job.id)
    if kept is not None:
        title, level = kept.title, stricter(LEVELS[kept.level], job.suggested_level)
        write_text(
            f"Se conservan el título y el nivel de [{kept.id}]."
            if level == kept.level
            else f"Se conserva el título de [{kept.id}]; el nivel sube a {level}, como pide el trabajo."
        )
    else:
        suggestion = free_title(suggest_title(job.file_name or ""), taken, suggested_day)
        title = ask(
            read_text,
            write_text,
            f"Título [{printable(suggestion, MAX_TITLE)}] (Enter acepta): ",
            _title_parser(suggestion, taken),
        )
        level = ask(
            read_text,
            write_text,
            f"Nivel [{job.suggested_level}] (normal o sensitive; Enter acepta): ",
            _level_parser(job.suggested_level),
        )
    shown = "sin fecha" if suggested_day is None else spanish_date(suggested_day)
    day = ask(
        read_text,
        write_text,
        f"Fecha del documento [{shown}] (Enter acepta, otra fecha o «{_NO_DATE}»): ",
        _date_parser(suggested_day),
    )
    return Answers(title=title, level=level, day=day, replaces=None if kept is None else kept.id)


# --- the review of a batch (D-23, D-32) -----------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One job of a batch, ready to be approved; ``repr`` shows no title."""

    job: DocumentJob
    answers: Answers
    reviewed: Reviewed = field(repr=False)


def _plan_row(
    reviewed: Reviewed,
    stored: list[DocumentSource],
    jobs: list[DocumentJob],
    near: NearDuplicate | None,
) -> Row | str:
    """The row of one job for a batch, or the closed reason it is left out for one-by-one review."""
    job = reviewed.job
    day = suggest_date(reviewed.text.pages)
    if job.replaces_source_id is not None:
        kept = next((s for s in stored if s.id == job.replaces_source_id), None)
        if kept is None:
            return "lo que reemplaza ya no existe"
        level = stricter(LEVELS[kept.level], job.suggested_level)
        return Row(job, Answers(kept.title, level, day, kept.id), reviewed)
    if candidate_for(reviewed, stored, near) is not None:
        return "puede ser una versión nueva de un documento guardado"
    title = suggest_title(job.file_name or "")
    if fold(title) in taken_titles(stored, jobs, keep=None, job_id=job.id):
        return _LEFT_OUT_TAKEN
    return Row(job, Answers(title, job.suggested_level, day, None), reviewed)


async def plan_batch(
    pool: list[DocumentJob], stored: list[DocumentSource], jobs: list[DocumentJob], owner: int
) -> tuple[list[Row], list[tuple[int, str]]]:
    """Split a batch into the rows to approve and the jobs left out with their reason.

    Args:
        pool: The read jobs of the batch.
        stored: The owner's stored sources.
        jobs: Every live job, for the titles the approved ones already hold (Q-I2).
        owner: The owner's entity id: the near-duplicate check reads only their sections.

    Returns:
        The rows, and ``(job id, reason)`` of each job left out, by id.
    """
    fingerprints = await stored_shingles(owner) if stored else {}
    rows: list[Row] = []
    left_out: list[tuple[int, str]] = []
    for job in pool:
        try:
            reviewed = await read_back(job)
        except DocumentRefusedError:
            left_out.append((job.id, "no se puede guardar su texto; revísalo solo"))
            continue
        near = closest_source(shingles([s.body for s in reviewed.sections]), fingerprints)
        planned = _plan_row(reviewed, stored, jobs, near)
        if isinstance(planned, str):
            left_out.append((job.id, planned))
        else:
            rows.append(planned)
    rows, again = _split_rereads(rows)  # before the titles: two re-reads share their source's title
    left_out += [(row.job.id, _LEFT_OUT_REREAD) for row in again]
    repeated = Counter(fold(row.answers.title) for row in rows)
    kept = [row for row in rows if repeated[fold(row.answers.title)] == 1]
    left_out += [(r.job.id, "su título se repite en el lote") for r in rows if r not in kept]
    return kept, sorted(left_out)


def _split_rereads(rows: list[Row]) -> tuple[list[Row], list[Row]]:
    """The rows to keep and the later re-reads of a source an earlier row already replaces."""
    first_per_source: dict[int, int] = {}
    for row in rows:  # the pool is by id: the oldest re-read of a source is the one that stays
        if row.answers.replaces is not None:
            first_per_source.setdefault(row.answers.replaces, row.job.id)
    again = [
        row
        for row in rows
        if row.answers.replaces is not None and first_per_source[row.answers.replaces] != row.job.id
    ]
    return [row for row in rows if row not in again], again


def row_line(row: Row, stored: list[DocumentSource]) -> str:
    """One row of the batch table: counts, the suggested title, level and date."""
    report, job, answers = row.reviewed.report, row.job, row.answers
    day = "sin fecha" if answers.day is None else spanish_date(answers.day)
    line = (
        f"  [{job.id}] «{printable(answers.title, MAX_TITLE)}», nivel {answers.level}, {day}, "
        f"{job.units_total} unidades, {len(row.reviewed.sections)} secciones, "
        f"{report.pages_doubtful} páginas dudosas"
    )
    before = next((s.sections for s in stored if s.id == answers.replaces), None)
    return line if before is None else f"{line}; re-lectura: antes {before} secciones"
