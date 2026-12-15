"""`iroko-admin docs add | replace | list | remove`: the owner's documents (Plan 0088, ADR 0034).

Server stopped, each under the owner's PIN (a title can be sensitive, so ``list`` too) and with one
``admin_audit`` row per attempt that holds the source id at most, never a title or a text. ``add``
extracts the file, drops each section that holds a code (a document with none left is refused),
asks the level when no flag gives it, shows the reading's report (pages, repeated lines, sections
dropped, time), the format, the sections, the characters and the first three lines, then asks
``SI``; it
copies the original to ``originals/`` before it stores (the owner's file stays where it is; a copy
that fails refuses the add, so no document is stored without its original), stores the source and
its sections in one transaction and embeds them if Ollama answers (else the conversation job
does). ``remove`` deletes for good through the deletion register, and with it the kept original
(the register unlinks it once no stored source and no live job holds the bytes). ``replace <id>
<file>`` (Plan 0093 D-14) is ``add`` of a new version: it keeps the old document's title and
level, asks only the document date (the suggestion of the queue's review), stores the new source
and its original first and forgets the old one through the register afterwards, so a failure
between the two leaves both versions and never none; a file already stored is refused as the
duplicate it is.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
import hashlib
import time
from typing import TYPE_CHECKING, Final

from server import db
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    record_admin_operation,
)
from server.memory.deletion_register import Deletion, DeletionKind, forget
from server.memory.document_extract import (
    DocumentRefusedError,
    ExtractedText,
    extract_text,
    progress_printer,
)
from server.memory.document_gate import (
    HEIC,
    NO_SOUND,
    NO_SPEECH,
    NO_TEXT,
    NO_TEXT_IN_IMAGE,
    OLD_OR_MACRO_OFFICE,
    UNKNOWN_FORMAT,
)
from server.memory.document_index import backfill_sections, fit_sections
from server.memory.document_originals import (
    CopiedOriginal,
    OriginalChangedError,
    copy_original,
    discard_copy,
)
from server.memory.document_originals_owed import owe
from server.memory.document_report import HOLDS_A_CODE, prepare_document, report_lines
from server.memory.document_sections import TOO_LONG
from server.memory.document_store import (
    DocumentExistsError,
    DocumentLevel,
    DocumentSource,
    NewSection,
    NewSource,
    insert_source,
    source_id_of,
    sources_of,
)
from server.memory.document_titles import (
    BAD_DATE,
    DEFAULT_TITLE,
    MAX_TITLE,
    clean_title,
    day_prompt,
    printable,
    read_day,
    suggest_date,
    suggest_title,
)
from server.settings import settings

if TYPE_CHECKING:
    from pathlib import Path

    import aiosqlite
    import httpx

    from server.memory.document_report import IngestionReport

__all__ = [
    "LEVELS",
    "NO_PIN",
    "PREVIEW_CHARS",
    "Confirm",
    "DocsRequest",
    "ReadText",
    "VerifyPin",
    "WriteText",
    "preview_lines",
    "run_docs",
]

type ReadText = Callable[[str], str]
type WriteText = Callable[[str], None]
type VerifyPin = Callable[[], Awaitable[bool]]
type Confirm = Callable[[], bool]

LEVELS: Final[dict[str, DocumentLevel]] = {"normal": "normal", "sensitive": "sensitive"}
_OPERATIONS: Final = {
    "add": AdminOperationKind.ADD,
    "list": AdminOperationKind.LIST,
    "replace": AdminOperationKind.CHANGE,
}
_PREVIEW_LINES: Final = 3
PREVIEW_CHARS: Final = 100
NO_PIN: Final = "Sin verificación de la persona titular: no se hizo nada."
_UNKNOWN: Final = "No hay un documento con ese id."
_BAD_LEVEL: Final = "El nivel es normal o sensitive."
_EXISTS: Final = "Ese archivo ya está guardado como documento."
_NO_COPY: Final = "No pude guardar una copia del archivo: no se guardó el documento."
_DATE_TRIES: Final = 3
# The audit row's notes of a replacement: the ids of the two documents and nothing else.
_REPLACES_NOTE: Final = "replaces:{old}"
_REPLACED_BY_NOTE: Final = "replaced_by:{new}"
# The audit row's closed reason when the original could not be kept.
_ORIGINAL: Final = "original"
# The audit row's note when sections were dropped: the count, never a text.
_DROPPED_NOTE: Final = "dropped_sections:{count}"
# The closed refusal reason of each extraction message, for the audit row (never the message);
# any other is `file`.
_REASONS: Final = {
    UNKNOWN_FORMAT: "format",
    HEIC: "format",
    OLD_OR_MACRO_OFFICE: "format",
    NO_TEXT: "no_text",
    NO_TEXT_IN_IMAGE: "no_text",
    NO_SPEECH: "no_text",
    NO_SOUND: "no_text",
    HOLDS_A_CODE: "secret",
    TOO_LONG: "too_long",
}
_HASH_CHUNK: Final = 1_048_576


@dataclass(frozen=True)
class DocsRequest:
    """One `docs` invocation, free of argparse."""

    action: str
    actor_label: str
    file: Path | None = None
    title: str | None = None
    level: str | None = None
    row_id: int | None = None


async def _audit(
    request: DocsRequest,
    operation: AdminOperationKind,
    now: str,
    *,
    source_id: int | None = None,
    refused: str | None = None,
    note: str | None = None,
    joined: bool = False,
) -> None:
    await record_admin_operation(
        actor_label=request.actor_label,
        actor_role=AdminActorRole.BUILDER,
        operation=operation,
        target_kind=TargetKind.DOCUMENT,
        field_id=None if source_id is None else str(source_id),
        target_entity_id=None,
        outcome=AdminOutcomeStatus.REFUSED if refused else AdminOutcomeStatus.APPLIED,
        reason=refused or note,
        recorded_at=now,
        manage_transaction=not joined,
    )


def _title(request: DocsRequest, path: Path) -> str:
    """The typed title, else the one the file name suggests: the queue's own rules (D-25)."""
    raw = clean_title(request.title or "") or suggest_title(path.name)
    return printable(raw, MAX_TITLE) or DEFAULT_TITLE


def _level(request: DocsRequest, read_text: ReadText) -> DocumentLevel | None:
    answer = request.level or read_text("Nivel (normal o sensitive): ").strip().lower()
    return LEVELS.get(answer)


def preview_lines(sections: list[NewSection]) -> list[str]:
    """The first lines of the kept sections (heading, then body): never a dropped section's.

    Args:
        sections: The kept sections, in order.

    Returns:
        At most ``_PREVIEW_LINES`` lines of at most ``PREVIEW_CHARS`` characters each.
    """
    lines: list[str] = []
    last_heading = ""
    for section in sections:
        if section.heading and section.heading != last_heading:
            lines.append(section.heading)
            last_heading = section.heading
        lines += [line.strip() for line in section.body.splitlines() if line.strip()]
        if len(lines) >= _PREVIEW_LINES:
            break
    return [line[:PREVIEW_CHARS] for line in lines[:_PREVIEW_LINES]]


async def _store(
    source: NewSource,
    sections: list[NewSection],
    request: DocsRequest,
    now: str,
    *,
    dropped: int,
    replaces: int | None = None,
) -> int:
    notes = [_REPLACES_NOTE.format(old=replaces)] if replaces is not None else []
    if dropped:
        notes.append(_DROPPED_NOTE.format(count=dropped))
    note = ";".join(notes) or None
    async with db.transaction() as conn:
        source_id = await insert_source(conn, source=source, sections=sections)
        await _audit(
            request, AdminOperationKind.ADD, now, source_id=source_id, note=note, joined=True
        )
    return source_id


async def _refuse(
    request: DocsRequest, now: str, write_text: WriteText, reason: str, message: str
) -> int:
    """Audit and print one refusal of ``add`` or ``replace``; return the exit code."""
    await _audit(request, _OPERATIONS[request.action], now, refused=reason)
    write_text(message)
    return 1


async def _keep_copy(
    path: Path, file_sha256: str, request: DocsRequest, now: str, write_text: WriteText
) -> CopiedOriginal | None:
    """Copy the file to ``originals/``; ``None`` once a refusal was printed (nothing is stored).

    The failure is of ours or of the file changing under us; the audit row and the message hold no
    path, name or error text.
    """
    try:
        return await asyncio.to_thread(copy_original, settings.documents_dir, path, file_sha256)
    except (OSError, OriginalChangedError, ValueError):
        await _refuse(request, now, write_text, _ORIGINAL, _NO_COPY)
        return None


def _file_sha256(path: Path) -> str | None:
    """The file's SHA-256, read in chunks (a scan may be 300 MB); ``None`` if it cannot be read.

    An unreadable file is refused right after by the extraction, with its own reason.
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


async def _readable(
    request: DocsRequest, path: Path, now: str, write_text: WriteText
) -> tuple[ExtractedText, list[NewSection], IngestionReport] | None:
    """The file's text, its kept sections and the report, or ``None`` once a refusal was printed.

    A section holding a code is dropped, not the document; a document with no section left, or
    whose kept text still holds a code, is refused (``prepare_document`` raises ``HOLDS_A_CODE``).
    """
    started = time.monotonic()
    try:
        text = extract_text(path, progress=progress_printer(path, write_text))
        sections, report = prepare_document(text, started_at=started)
    except DocumentRefusedError as exc:
        await _refuse(request, now, write_text, _REASONS.get(exc.reason, "file"), exc.reason)
        return None
    return text, sections, report


def _show(
    text: ExtractedText,
    level: str,
    sections: list[NewSection],
    report: IngestionReport,
    write_text: WriteText,
) -> None:
    for line in report_lines(report):
        write_text(line)
    write_text(
        f"Formato: {text.format}; nivel: {level}; {len(sections)} secciones; "
        f"{sum(len(s.body) for s in sections)} caracteres. Primeras líneas:"
    )
    for line in preview_lines(sections):
        write_text(f"  {line}")


@dataclass(frozen=True)
class _Reading:
    """What ``add`` and ``replace`` read from the owner's file before they ask anything."""

    path: Path
    file_sha256: str | None
    text: ExtractedText = field(repr=False)
    sections: list[NewSection] = field(repr=False)
    report: IngestionReport


async def _read_file(
    request: DocsRequest, owner: int, now: str, write_text: WriteText
) -> _Reading | None:
    """Hash and read the file; ``None`` once a refusal was printed (the same file is never twice)."""
    path = request.file
    if path is None:
        write_text(f"docs {request.action} necesita el archivo.")
        return None
    file_sha256 = _file_sha256(path)
    # Before the reading, which can take minutes: the same file is never stored twice.
    if file_sha256 is not None and await source_id_of(
        owner_entity_id=owner, file_sha256=file_sha256
    ):
        await _refuse(request, now, write_text, "exists", _EXISTS)
        return None
    readable = await _readable(request, path, now, write_text)
    if readable is None:
        return None
    return _Reading(path, file_sha256, *readable)


async def _keep_and_store(
    request: DocsRequest,
    reading: _Reading,
    *,
    owner: int,
    title: str,
    level: DocumentLevel,
    sections: list[NewSection],
    day: date | None,
    now: str,
    write_text: WriteText,
    replaces: int | None = None,
) -> int | None:
    """Keep the original, then store the source; the new source id, or ``None`` once refused.

    The copy is made first (a copy that fails refuses, so no document is stored without its
    original) and taken back when the store then fails and this run made it. Its hash is owed
    before the copy, so a crash in between leaves nothing the sweep cannot find.
    """
    file_sha256 = reading.file_sha256 or hashlib.sha256(reading.path.read_bytes()).hexdigest()
    # Owed before the copy exists: a crash between the copy and the store leaves a file the next
    # sweep finds; storing the source takes the hash off the list in its own transaction.
    await owe(file_sha256)
    copied = await _keep_copy(reading.path, file_sha256, request, now, write_text)
    if copied is None:
        return None
    source = NewSource(
        owner_entity_id=owner,
        title=title,
        file_sha256=file_sha256,
        format=reading.text.format,
        level=level,
        channel="admin_local",
        loaded_at=now,
        loaded_by_entity_id=owner,
        document_date=day,
    )
    stored = False
    try:
        source_id = await _store(
            source,
            sections,
            request,
            now,
            dropped=reading.report.sections_dropped,
            replaces=replaces,
        )
        stored = True
    except DocumentExistsError:
        await _refuse(request, now, write_text, "exists", _EXISTS)
        return None
    finally:
        if not stored:  # no source holds the copy this run made: it goes (never a kept one)
            await asyncio.to_thread(discard_copy, settings.documents_dir, copied)
    return source_id


async def _add(
    request: DocsRequest,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    *,
    confirm: Confirm,
    client: httpx.AsyncClient,
) -> int:
    reading = await _read_file(request, owner, now, write_text)
    if reading is None:
        return 1
    level = _level(request, read_text)
    if level is None:
        write_text(_BAD_LEVEL)
        return 1
    title = _title(request, reading.path)
    try:
        # Cutting again to fit the window can add sections, and refuses a document that passes the cap.
        sections = await fit_sections(
            client, reading.sections, title=title, stored_format=reading.text.format
        )
    except DocumentRefusedError:
        return await _refuse(request, now, write_text, "too_long", TOO_LONG)
    _show(reading.text, level, sections, reading.report, write_text)
    if not confirm():
        return 1
    source_id = await _keep_and_store(
        request,
        reading,
        owner=owner,
        title=title,
        level=level,
        sections=sections,
        day=None,
        now=now,
        write_text=write_text,
    )
    if source_id is None:
        return 1
    # What Ollama does not embed now, the conversation job does.
    embedded = await backfill_sections(client, limit=len(sections))
    write_text(
        f"Documento guardado [{source_id}]; {embedded} de {len(sections)} secciones con vector."
    )
    return 0


def _ask_day(
    read_text: ReadText, write_text: WriteText, pages: tuple[str, ...]
) -> tuple[bool, date | None]:
    """Ask the document date with the suggestion of its first pages, up to three times.

    Returns:
        ``(True, day)`` for an answer ``read_day`` understood (``day`` is ``None`` for «sin
        fecha»); ``(False, None)`` after three answers that were not a date.
    """
    suggested = suggest_date(pages)
    for _ in range(_DATE_TRIES):
        understood, day = read_day(read_text(day_prompt(suggested)), suggested)
        if understood:
            return True, day
        write_text(BAD_DATE)
    return False, None


async def _replace(  # noqa: PLR0911 - one audited refusal per closed reason
    request: DocsRequest,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    *,
    confirm: Confirm,
    client: httpx.AsyncClient,
) -> int:
    old = await _stored(owner, request.row_id)
    if old is None:
        return await _refuse(request, now, write_text, "unknown", _UNKNOWN)
    reading = await _read_file(request, owner, now, write_text)
    if reading is None:
        return 1
    try:
        sections = await fit_sections(
            client, reading.sections, title=old.title, stored_format=reading.text.format
        )
    except DocumentRefusedError:
        return await _refuse(request, now, write_text, "too_long", TOO_LONG)
    asked, day = _ask_day(read_text, write_text, reading.text.pages)
    if not asked:
        return await _refuse(request, now, write_text, "date", BAD_DATE)
    write_text(
        f"Reemplaza [{old.id}] {printable(old.title, MAX_TITLE)}: se conservan el título y el nivel."
    )
    _show(reading.text, old.level, sections, reading.report, write_text)
    if not confirm():
        return 1
    source_id = await _keep_and_store(
        request,
        reading,
        owner=owner,
        title=old.title,
        level=LEVELS[old.level],
        sections=sections,
        day=day,
        now=now,
        write_text=write_text,
        replaces=old.id,
    )
    if source_id is None:
        return 1

    async def audit(_conn: aiosqlite.Connection) -> None:
        note = _REPLACED_BY_NOTE.format(new=source_id)
        await _audit(
            request, AdminOperationKind.DELETE, now, source_id=old.id, note=note, joined=True
        )

    # The new version is stored before the old one is forgotten: a failure here leaves both.
    await forget(
        [Deletion(DeletionKind.DOCUMENT, old.id)], now=datetime.fromisoformat(now), audit=audit
    )
    embedded = await backfill_sections(client, limit=len(sections))
    write_text(
        f"Documento reemplazado [{source_id}]; {embedded} de {len(sections)} secciones con vector."
    )
    return 0


async def _list(request: DocsRequest, owner: int, write_text: WriteText, now: str) -> int:
    write_text("Documentos:")
    for source in await sources_of(owner_entity_id=owner):
        write_text(
            f"  [{source.id}] {source.title} ({source.format}, {source.level}, "
            f"{source.sections} secciones, {source.characters} caracteres, {source.loaded_at})"
        )
    await _audit(request, AdminOperationKind.LIST, now)
    return 0


async def _stored(owner: int, row_id: int | None) -> DocumentSource | None:
    """The owner's stored source with this id, or ``None``."""
    return next((s for s in await sources_of(owner_entity_id=owner) if s.id == row_id), None)


async def _remove(
    request: DocsRequest, owner: int, write_text: WriteText, now: str, *, confirm: Confirm
) -> int:
    source = await _stored(owner, request.row_id)
    if source is None:
        await _audit(request, AdminOperationKind.DELETE, now, refused="unknown")
        write_text(_UNKNOWN)
        return 1
    write_text(f"Se borra para siempre [{source.id}] {source.title} ({source.sections} secciones).")
    if not confirm():
        return 1

    async def audit(_conn: aiosqlite.Connection) -> None:
        await _audit(request, AdminOperationKind.DELETE, now, source_id=source.id, joined=True)

    await forget(
        [Deletion(DeletionKind.DOCUMENT, source.id)], now=datetime.fromisoformat(now), audit=audit
    )
    write_text("Documento borrado.")
    return 0


async def run_docs(
    request: DocsRequest,
    *,
    owner: int,
    read_text: ReadText,
    write_text: WriteText,
    now: str,
    verify_pin: VerifyPin,
    confirm: Confirm,
    client: httpx.AsyncClient,
) -> int:
    """Run one `docs` action under the owner's PIN.

    Args:
        request: The action and its arguments.
        owner: The ready owner's entity id.
        read_text: Prompts for and returns one visible line.
        write_text: Prints one line (this terminal only).
        now: UTC ISO 8601 with microseconds, shared by the operation and its audit row.
        verify_pin: Asks and verifies the owner's PIN.
        confirm: Asks ``SI`` (honours ``--dry-run``).
        client: The command's own HTTP client to Ollama (``iroko-admin`` runs with the server
            stopped, so the lifespan's client does not exist).

    Returns:
        ``0`` on success, ``1`` on a refusal or a cancelled action.
    """
    if not await verify_pin():
        await _audit(
            request, _OPERATIONS.get(request.action, AdminOperationKind.DELETE), now, refused="pin"
        )
        write_text(NO_PIN)
        return 1
    match request.action:
        case "add":
            return await _add(
                request, owner, read_text, write_text, now, confirm=confirm, client=client
            )
        case "replace":
            return await _replace(
                request, owner, read_text, write_text, now, confirm=confirm, client=client
            )
        case "list":
            return await _list(request, owner, write_text, now)
        case _:
            return await _remove(request, owner, write_text, now, confirm=confirm)
