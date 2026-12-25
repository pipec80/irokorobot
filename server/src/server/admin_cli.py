"""The `iroko-admin` command: the local amendment path after the alta closes (Plan 0073).

Local administration (ADR 0025 decisions 2 level A, 4, 11): whoever runs it on the server's
machine, with the server stopped, over SSH. It opens an existing database at the latest schema and
never creates or migrates one (``backup`` alone takes an older one, to save it as it is, and
``restore`` alone puts one in place and brings it up to date, Plan 0097), prints
the database it uses, shows the pool, the contacts, each section's status and the audit, and edits
a datum through the canonical writers (channel ``admin_local``). A value is read from standard
input, never from an argument, so it never lands in the shell history; a write to sensitive data or
a contact asks for the owner's PIN; every write asks for confirmation and honours ``--dry-run``. No
value reaches a log.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import getpass
from pathlib import Path
import sqlite3
import sys
from typing import TYPE_CHECKING, Final

import httpx

from server import db
from server.backup.restore import RESTORE_PENDING, restore_pending
from server.backup.restore_command import run_restore, waiting_warning
from server.backup.run import advice, last_backup_at, remove_leftover_restoring, run_backup
from server.backup.workers import finish_despite_cancel
from server.cognition.clock import utc_now
from server.conversation_admin import export_records, summary_line
from server.exceptions import (
    AdminPinError,
    BackupError,
    BackupFailure,
    BrainMemoryError,
    ExportPlaceError,
)
from server.memory.admin_audit import (
    AdminActorRole,
    AdminOperationKind,
    AdminOutcomeStatus,
    TargetKind,
    list_admin_operations,
    record_admin_operation,
)
from server.memory.admin_docs import DocsRequest, ReadText, WriteText, run_docs
from server.memory.admin_docs_queue import QUEUE_ACTIONS, QueueRequest, run_queue
from server.memory.admin_forget import (
    ForgetKind,
    archive_groups,
    audit_archive,
    audit_refused_forget,
    forget_for_good,
    plan_forget,
    restore_archive_group,
)
from server.memory.admin_ops import (
    AdminActor,
    AdminOutcome,
    ContactTerms,
    SideLabel,
    apply_contact_edit,
    apply_literal_edit,
    apply_revoke,
    apply_side_label,
    requires_owner_verification,
)
from server.memory.admin_pin import verify_owner_pin
from server.memory.admin_readiness import derive_section_presence, recompute_readiness
from server.memory.care_contacts import list_active_contacts
from server.memory.commissioning import (
    Section,
    SectionStatus,
    get_latest_commissioning,
    list_section_statuses,
)
from server.memory.conversation_consent import (
    CONVERSATION_NOTICE_VERSION,
    grant_conversation_consent,
    load_conversation_notice,
)
from server.memory.conversation_record import list_records
from server.memory.data_export import export_counts, gather_export, holds_nothing
from server.memory.db_health import check_health, health_failed, render_health
from server.memory.declarative import entity_names
from server.memory.deletion_register import (
    forget_record,
    replay_register,
    waiting_deletions,
    withdraw_conversation_consent,
)
from server.memory.document_jobs import release_store_claims
from server.memory.entity_labels import get_person_label
from server.memory.export_files import export_folder, folder_name, write_export
from server.memory.export_model import ExportScope, ExportScopeKind
from server.memory.owner_credentials import get_ready_owner
from server.memory.relational_v4 import (
    EntityRelationV4,
    LiteralFactV4,
    list_active_facts,
    list_active_relations,
)
from server.personal_setup import check_db_available
from server.settings import settings
from server.timestamps import instant_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["main", "run_admin_command"]

_PROBE_TIMEOUT_S = 2.0
_BACKUP_STARTING: Final = "Respaldando: puede tardar unos minutos, no desconectes el disco."
_BACKUP_INTERRUPTED: Final = (
    "Respaldo interrumpido: espera a que termine el paso en curso y no desconectes el disco."
)
_CHECK_INTERRUPTED: Final = (
    "Revisión del repositorio interrumpida: el respaldo ya quedó guardado. Espera a que termine "
    "el paso en curso y no desconectes el disco."
)
_CONFIRM = "SI"  # the typed confirmation word, not a secret
_MAX_PIN_TRIES = 3
_DEFAULT_ACTOR = "local-admin"
_KINDS = {
    "literal": TargetKind.POOL_LITERAL,
    "relation": TargetKind.POOL_RELATION,
    "contact": TargetKind.CARE_CONTACT,
}
_REMINDER = (
    "Este informe queda en el historial de la terminal: limpia la pantalla al terminar (cls)."
)
# The sides each labelling verb accepts (Plan 0080 D-7); the parser offers the same words.
_LABEL_SIDES: dict[str, tuple[SideLabel, SideLabel]] = {
    "label-parent": ("mother", "father"),
    "label-child": ("daughter", "son"),
}
# Each side word as the typed literal the writer takes (a plain ``str`` is not one).
_SIDE_BY_WORD: dict[str, SideLabel] = {
    side: side for sides in _LABEL_SIDES.values() for side in sides
}


class _RefusedError(Exception):
    """A refusal of the command itself; its message is closed and printed as is."""


@dataclass(frozen=True)
class AdminRequest:
    """One parsed invocation of `iroko-admin` (free of argparse)."""

    command: str
    field: str | None = None
    kind: str | None = None
    row_id: int | None = None
    person_id: int | None = None
    role: str | None = None
    order: int | None = None
    limit: int = 50
    dry_run: bool = False
    actor_label: str = _DEFAULT_ACTOR
    action: str | None = None
    out: Path | None = None
    side: str | None = None
    name: str | None = None
    at: str | None = None
    file: Path | None = None
    title: str | None = None
    level: str | None = None
    now_job: int | None = None
    all_jobs: bool = False
    rereads: bool = False
    snapshot: str | None = None
    list_only: bool = False


def _runs_with_server(request: AdminRequest) -> bool:
    """Whether this is a `docs` action of the loading queue, which runs with the server up.

    These four never replay the deletion register, never ask for the database lock up front and
    are not refused because the server answers: each of their writes is one short transaction
    (Plan 0093 Task 7).
    """
    return request.command == "docs" and request.action in QUEUE_ACTIONS


def _actor(request: AdminRequest) -> AdminActor:
    return AdminActor(label=request.actor_label, role=AdminActorRole.BUILDER)


async def _owner() -> int:
    """Return the ready owner's entity id, or refuse."""
    owner = await get_ready_owner()
    if owner is None:
        raise _RefusedError(
            "No hay una persona titular lista: corre `just setup-personal` primero."
        )
    return owner


async def _grant_pin_if_needed(
    *, required: bool, read_secret: ReadText, write_text: WriteText
) -> bool:
    """Prompt and verify the owner PIN when the operation needs it; return whether it is verified.

    The PIN is read through ``read_secret`` (``getpass`` in ``main``), so it never echoes to the
    terminal or the shell history. A write that does not need the PIN returns ``True`` at once.
    """
    if not required:
        return True
    for attempt in range(_MAX_PIN_TRIES):
        try:
            await verify_owner_pin(read_secret("PIN de la persona titular: "))
        except AdminPinError:
            left = _MAX_PIN_TRIES - attempt - 1
            write_text(
                f"PIN incorrecto. Intentos restantes: {left}." if left else "PIN incorrecto."
            )
        else:
            return True
    return False


def _announce_outcome(outcome: AdminOutcome, write_text: WriteText) -> int:
    """Print the outcome and return the exit code."""
    if outcome.status.value == "applied":
        write_text(f"Operación aplicada ({outcome.operation.value}).")
        return 0
    write_text(f"Operación rechazada ({outcome.operation.value}): {outcome.reason}.")
    return 1


# --- the read sub-commands ------------------------------------------------------------------------


def _archived_mark(row: LiteralFactV4 | EntityRelationV4) -> str:
    """`` [archivado]`` for a row the owner set aside by voice (Plan 0086 D-8), else nothing."""
    return " [archivado]" if row.archived_at is not None else ""


async def _other_person(owner: int, relation: EntityRelationV4) -> str:
    """Return `` (name)`` of the person at the end of the relation that is not the owner."""
    other = (
        relation.target_entity_id
        if relation.source_entity_id == owner
        else relation.source_entity_id
    )
    label = await get_person_label(entity_id=other)
    return "" if label is None else f" ({label.display_name})"


async def _list(owner: int, write_text: WriteText) -> int:
    """Print the owner's pool literals, relations and contacts (values, this terminal only).

    Every relation carries the other person's name, so the ids of the relatives and the children
    can be told apart before ``label-parent`` or ``label-child``.
    """
    write_text("Datos del pozo (hechos):")
    for fact in await list_active_facts(owner, include_archived=True):
        write_text(f"  [{fact.id}] {fact.predicate}: {fact.value_text}{_archived_mark(fact)}")
    write_text("Relaciones:")
    for relation in await list_active_relations(owner, include_archived=True):
        write_text(
            f"  [{relation.id}] {relation.predicate} -> {relation.target_entity_id}"
            f"{await _other_person(owner, relation)}{_archived_mark(relation)}"
        )
    write_text("Contactos:")
    for contact in await list_active_contacts(owner):
        order = "-" if contact.call_order is None else contact.call_order
        write_text(
            f"  [{contact.id}] {contact.role.value} ({order}) "
            f"persona={contact.contact_entity_id} {contact.phone}"
        )
    write_text(_REMINDER)
    return 0


async def _audit(limit: int, write_text: WriteText) -> int:
    """Print the most recent admin operations, with no value."""
    write_text("Auditoría (sin valores):")
    for row in await list_admin_operations(limit):
        field_id = row.field_id or "-"
        write_text(
            f"  {row.recorded_at} {row.operation.value} {row.target_kind.value} "
            f"{field_id} -> {row.outcome.value}{'' if row.reason is None else f' [{row.reason}]'}"
        )
    return 0


# --- the write sub-commands -----------------------------------------------------------------------


async def _edit_literal(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Add or change one owner pool literal; the value is read from standard input."""
    field_id = request.field or ""
    value = read_text(f"Valor para «{field_id}» (se lee de la entrada estándar): ").strip()
    if not value:
        raise _RefusedError("No se escribió ningún valor: nada que guardar.")
    write_text(f"{request.command}: {field_id} = {value}")
    if not _confirm(request, read_text, write_text):
        return 1
    required = requires_owner_verification(
        target_kind=TargetKind.POOL_LITERAL, predicate=field_id, subject_is_owner=True
    )
    if not await _grant_pin_if_needed(
        required=required, read_secret=read_secret, write_text=write_text
    ):
        write_text("Sin verificación de la persona titular: no se escribió nada.")
        return 1
    outcome = await apply_literal_edit(
        actor=_actor(request),
        owner_entity_id=owner,
        subject_entity_id=owner,
        predicate=field_id,
        value=value,
        kind=AdminOperationKind(request.command),
        now=now,
        owner_verified=True,
    )
    return _announce_outcome(outcome, write_text)


async def _revoke(
    request: AdminRequest,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Revoke a row by kind and id (the id comes from `list`)."""
    target_kind = _KINDS.get(request.kind or "")
    if target_kind is None or request.row_id is None:
        raise _RefusedError("revoke necesita un tipo (literal|relation|contact) y un id.")
    write_text(f"revoke: {request.kind} [{request.row_id}]")
    if not _confirm(request, read_text, write_text):
        return 1
    # Revoking a contact, a relation (a third party) or a non-owner fact needs the PIN; the owner's
    # own pool literal does not, but we cannot cheaply know the subject here, so a contact/relation
    # always asks and a literal asks unless it is a plain owner field (conservative: always ask).
    required = target_kind is not TargetKind.POOL_LITERAL or True
    if not await _grant_pin_if_needed(
        required=required, read_secret=read_secret, write_text=write_text
    ):
        write_text("Sin verificación de la persona titular: no se revocó nada.")
        return 1
    outcome = await apply_revoke(
        actor=_actor(request),
        target_kind=target_kind,
        target_id=request.row_id,
        subject_is_owner=target_kind is TargetKind.POOL_LITERAL,
        predicate=None,
        now=now,
        owner_verified=True,
    )
    return _announce_outcome(outcome, write_text)


async def _change_contact(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Change an existing contact's phone (by its id from `list`); role and flags are kept."""
    if request.row_id is None:
        raise _RefusedError("change-contact necesita el id del contacto (de `list`).")
    current = next((c for c in await list_active_contacts(owner) if c.id == request.row_id), None)
    if current is None:
        raise _RefusedError("No hay un contacto activo con ese id.")
    phone = read_text("Nuevo teléfono (entrada estándar): ").strip()
    if not phone:
        raise _RefusedError("No se escribió ningún teléfono.")
    write_text(f"change-contact [{request.row_id}] nuevo teléfono")
    if not _confirm(request, read_text, write_text):
        return 1
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        write_text("Sin verificación de la persona titular: no se cambió nada.")
        return 1
    terms = ContactTerms(
        phone=phone,
        phone_alt=current.phone_alt,
        relationship=current.relationship,
        call_order=current.call_order,
        has_key=current.has_key,
        may_receive_health_info=current.may_receive_health_info,
        may_view_activity=current.may_view_activity,
    )
    outcome = await apply_contact_edit(
        actor=_actor(request),
        owner_entity_id=owner,
        contact_entity_id=current.contact_entity_id,
        role=current.role,
        terms=terms,
        kind=AdminOperationKind.CHANGE,
        now=now,
        owner_verified=True,
    )
    return _announce_outcome(outcome, write_text)


async def _label_side(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Say which side an unlabelled relative or child is (`label-parent`, `label-child`).

    The row id comes from `list`; the owner's PIN is always asked (a third party). The command
    prints no name.
    """
    sides = _LABEL_SIDES.get(request.command, ())
    side = _SIDE_BY_WORD.get(request.side or "")
    if request.row_id is None or side is None or side not in sides:
        raise _RefusedError(
            f"{request.command} necesita el id de la fila (de `list`) y uno de: {', '.join(sides)}."
        )
    write_text(f"{request.command} [{request.row_id}] {side}")
    if not _confirm(request, read_text, write_text):
        return 1
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        write_text("Sin verificación de la persona titular: no se cambió nada.")
        return 1
    outcome = await apply_side_label(
        actor=_actor(request),
        owner_entity_id=owner,
        relation_id=request.row_id,
        side=side,
        now=now,
        owner_verified=True,
    )
    return _announce_outcome(outcome, write_text)


def _confirm(request: AdminRequest, read_text: ReadText, write_text: WriteText) -> bool:
    """A dry run never writes; otherwise the operator types the confirmation word."""
    if request.dry_run:
        write_text("Prueba en seco: no se escribió nada.")
        return False
    if read_text(f"Escribe {_CONFIRM} para confirmar: ") != _CONFIRM:
        write_text("Operación cancelada.")
        return False
    return True


# --- status: the frozen acta beside the read-only recompute (Plan 0073 Task 7, C-2) --------------


async def _status(owner: int, write_text: WriteText) -> int:
    """Print the frozen section statuses beside the rows now, then the recomputed readiness.

    It edits nothing: `recompute_readiness` reads the active rows and the acta's frozen hardware.
    """
    record = await get_latest_commissioning()
    frozen = None if record is None else await list_section_statuses(record.id)
    presence = await derive_section_presence(owner)
    write_text("Secciones (acta vs. filas actuales):")
    for section in Section:
        acta = "-" if frozen is None else frozen[section].value
        now_has = "con datos" if presence[section] else "sin datos"
        diverges = (
            frozen is not None
            and (frozen[section] is SectionStatus.PROVIDED) != (presence[section])
        )
        write_text(
            f"  {section.value}: acta={acta} ahora={now_has}{'  <- difiere' if diverges else ''}"
        )
    write_text("Preparación de capacidades (recomputada):")
    for item in await recompute_readiness(owner):
        write_text(f"  {item.capability.value}: {item.verdict.value}")
    return 0


# --- the conversation record (Plan 0076, ADR 0027) ------------------------------------------------

_CONVERSATION_ACTIONS = ("list", "export", "delete", "consent-grant", "consent-revoke")
_EXPORT_REMINDER = (
    "Los archivos tienen texto de conversaciones: bórralos cuando termines de leerlos."
)


async def _audit_conversation(
    request: AdminRequest,
    operation: AdminOperationKind,
    target: TargetKind,
    *,
    owner: int,
    now: str,
    refused: bool = False,
) -> None:
    """Write the one audit row of a conversation operation; it never holds a text."""
    await record_admin_operation(
        actor_label=request.actor_label,
        actor_role=AdminActorRole.BUILDER,
        operation=operation,
        target_kind=target,
        field_id=None if request.row_id is None else str(request.row_id),
        target_entity_id=owner if target is TargetKind.CONVERSATION_CONSENT else None,
        outcome=AdminOutcomeStatus.REFUSED if refused else AdminOutcomeStatus.APPLIED,
        reason="pin" if refused else None,
        recorded_at=now,
    )


def _conversation_operation(request: AdminRequest) -> tuple[AdminOperationKind, TargetKind, str]:
    """Return the audited operation, its target and the line that describes it."""
    match request.action:
        case "export":
            if request.out is None:
                raise _RefusedError("export necesita --out con la carpeta de destino.")
            which = "todas" if request.row_id is None else f"la {request.row_id}"
            return (
                AdminOperationKind.EXPORT,
                TargetKind.CONVERSATION_RECORD,
                f"exportar conversaciones ({which}) a {request.out}",
            )
        case "delete":
            if request.row_id is None:
                raise _RefusedError("delete necesita --id con el número de la conversación.")
            return (
                AdminOperationKind.DELETE,
                TargetKind.CONVERSATION_RECORD,
                f"borrar la conversación {request.row_id} y su resumen",
            )
        case "consent-grant":
            return (
                AdminOperationKind.GRANT,
                TargetKind.CONVERSATION_CONSENT,
                "autorizar el registro de conversaciones",
            )
        case "consent-revoke":
            return (
                AdminOperationKind.REVOKE,
                TargetKind.CONVERSATION_CONSENT,
                "revocar el registro y BORRAR todas las conversaciones y sus resúmenes",
            )
    raise _RefusedError(f"Acción desconocida: {request.action}.")


async def _apply_conversation(request: AdminRequest, owner: int, now: str) -> str:
    """Apply one confirmed, PIN-verified conversation operation and return its closing line."""
    match request.action, request.out, request.row_id:
        case "export", Path() as out, record_id:
            written = await export_records(out, record_id=record_id)
            return f"Exportadas {written} conversaciones a {out}. {_EXPORT_REMINDER}"
        case "delete", _, int() as record_id:
            deleted = await forget_record(record_id, now=datetime.fromisoformat(now))
            return "Conversación borrada." if deleted else "No hay una conversación con ese número."
        case "consent-grant", _, _:
            await grant_conversation_consent(
                owner, notice_version=CONVERSATION_NOTICE_VERSION, now=datetime.fromisoformat(now)
            )
            return "Registro de conversaciones autorizado."
    count = await withdraw_conversation_consent(owner, now=datetime.fromisoformat(now))
    return f"Consentimiento revocado: se borraron {count} conversaciones."


async def _conversations(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """List the record (no PIN, no text), or export, delete, grant or revoke under the PIN."""
    if request.action == "list":
        summaries = await list_records(limit=request.limit)
        for summary in summaries:
            write_text(summary_line(summary))
        if not summaries:
            write_text("No hay conversaciones guardadas.")
        return 0
    operation, target, description = _conversation_operation(request)
    if request.action == "consent-grant":
        write_text(load_conversation_notice())
    write_text(f"conversations: {description}")
    if not _confirm(request, read_text, write_text):
        return 1
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        await _audit_conversation(request, operation, target, owner=owner, now=now, refused=True)
        write_text("Sin verificación de la persona titular: no se hizo nada.")
        return 1
    write_text(await _apply_conversation(request, owner, now))
    await _audit_conversation(request, operation, target, owner=owner, now=now)
    return 0


# --- forgetting for good and restoring an archive (Plan 0086 D-13) -------------------------------


async def _forget(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Under the PIN, show what a deletion for good reaches, then delete it and audit it.

    The PIN comes first, so nothing about what is stored is shown to someone without it.
    """
    plan = await plan_forget(
        ForgetKind(request.kind or ""),
        owner_entity_id=owner,
        row_id=request.row_id,
        words=request.name,
        now=now,
    )
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        await audit_refused_forget(plan, actor=_actor(request), reason="pin", now=now)
        write_text("Sin verificación de la persona titular: no se borró nada.")
        return 1
    if plan.refusal is not None:
        await audit_refused_forget(plan, actor=_actor(request), reason="refused", now=now)
        write_text(plan.refusal)
        return 1
    for line in plan.lines:
        write_text(line)
    write_text("Esto no se puede deshacer.")
    if not _confirm(request, read_text, write_text):
        return 1
    try:
        result = await forget_for_good(plan, actor=_actor(request), now=now)
    except BrainMemoryError:
        await audit_refused_forget(plan, actor=_actor(request), reason="key", now=now)
        write_text(
            "No se borró nada: la persona todavía tiene datos de identidad (rol, credencial, "
            "consentimiento o perfil, aunque estén revocados)."
        )
        return 1
    write_text(f"Borrado para siempre: {result.rows} filas.")
    if not result.checkpointed:
        write_text(
            "Aviso: el registro de escritura no se pudo vaciar todavía; se vacía en la próxima "
            "operación. Cierra otros programas que lean la base."
        )
    return 0


async def _archive(
    request: AdminRequest,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """List what was set aside by voice, or bring one group back; both under the PIN."""
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        await audit_archive(_actor(request), refused="pin", now=now)
        write_text("Sin verificación de la persona titular: no se hizo nada.")
        return 1
    if request.action == "list":
        await audit_archive(_actor(request), refused=None, now=now)
        groups = await archive_groups()
        for group in groups:
            write_text(
                f"{group.at}: {group.facts} datos, {group.relations} relaciones, "
                f"{group.units} recuerdos, {group.topics} temas"
            )
            for text in group.texts:
                write_text(f"  {text}")
        if not groups:
            write_text("No hay nada archivado.")
        return 0
    if request.at is None:
        raise _RefusedError("restore necesita --at con el instante que muestra `archive list`.")
    if request.at not in {group.at for group in await archive_groups()}:
        raise _RefusedError("No hay nada archivado en ese instante: revisa `archive list`.")
    write_text(f"archive: recuperar lo archivado en {request.at}")
    if not _confirm(request, read_text, write_text):
        return 1
    counts = await restore_archive_group(request.at, actor=_actor(request), now=now)
    write_text(f"Recuperado: {counts.total} filas.")
    return 0


# --- the export of the household data (Plan 0087, ADR 0032 decision 8) ----------------------------

_REPOSITORY = Path(__file__).resolve().parents[3]
_EXPORT_FILES_REMINDER = (
    "Tienen datos personales: guárdalos en un disco cifrado, nunca en una carpeta sincronizada, "
    "y bórralos cuando ya no los necesites."
)


def _export_scope(request: AdminRequest) -> ExportScope:
    """The scope the invocation names, or a refusal before anything is asked."""
    if request.kind == ExportScopeKind.ALL.value:
        return ExportScope(kind=ExportScopeKind.ALL)
    if (request.row_id is None) == (request.name is None):
        raise _RefusedError(
            "export person necesita el id de la persona (de `list`) o --name, uno de los dos."
        )
    return ExportScope(kind=ExportScopeKind.PERSON, entity_id=request.row_id, words=request.name)


async def _audit_export(
    request: AdminRequest, scope: ExportScope, *, now: str, refused: str | None = None
) -> None:
    """Write the one audit row of an export attempt: the scope's kind and id, never a name.

    The typed id stays in ``field_id``; ``target_entity_id`` is a key to ``entities``, so an id
    that names no entity (a typo) is audited with ``NULL`` there instead of failing the row.
    """
    entity = scope.entity_id
    if entity is not None and not await entity_names(entity):
        entity = None
    field_id = (
        "all"
        if scope.kind is ExportScopeKind.ALL
        else "person"
        if scope.entity_id is None
        else f"person:{scope.entity_id}"
    )
    await record_admin_operation(
        actor_label=request.actor_label,
        actor_role=AdminActorRole.BUILDER,
        operation=AdminOperationKind.EXPORT,
        target_kind=TargetKind.HOUSEHOLD_DATA,
        field_id=field_id,
        target_entity_id=entity,
        outcome=AdminOutcomeStatus.REFUSED if refused else AdminOutcomeStatus.APPLIED,
        reason=refused,
        recorded_at=now,
    )


async def _export(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Under the PIN, show the counts of everything or of one person, then write both files.

    The order of ``forget``: the PIN first (nothing about what is stored is shown without it),
    then the folder, the counts, ``SI``, the files and the audit row (D-2).
    """
    scope = _export_scope(request)
    if not await _grant_pin_if_needed(
        required=True, read_secret=read_secret, write_text=write_text
    ):
        await _audit_export(request, scope, now=now, refused="pin")
        write_text("Sin verificación de la persona titular: no se exportó nada.")
        return 1
    try:
        folder = export_folder(
            request.out,
            repository=_REPOSITORY,
            data_dir=settings.brain_db_path.parent,
            name=folder_name(scope, now),
        )
    except ExportPlaceError as exc:
        await _audit_export(request, scope, now=now, refused="place")
        write_text(str(exc))
        return 1
    document = await gather_export(scope, owner_entity_id=owner, now=now)
    if scope.kind is ExportScopeKind.PERSON and holds_nothing(document):
        await _audit_export(request, scope, now=now, refused="empty")
        write_text("No hay nada guardado de esa persona.")
        return 1
    for line in export_counts(document):
        write_text(line)
    write_text(f"Carpeta: {folder}")
    if not _confirm(request, read_text, write_text):
        return 1
    try:
        write_export(document, folder)
    except OSError:
        await _audit_export(request, scope, now=now, refused="write")
        write_text("No se pudo escribir la exportación: no quedó nada a medias.")
        return 1
    await _audit_export(request, scope, now=now)
    write_text(f"Exportado a {folder}: exportacion.md y exportacion.json. {_EXPORT_FILES_REMINDER}")
    return 0


# --- the dispatcher and the entry point -----------------------------------------------------------


async def _read_command(request: AdminRequest, owner: int, write_text: WriteText) -> int:
    """Run one of the read-only sub-commands (``list``, ``status``, ``audit``)."""
    if request.command == "list":
        return await _list(owner, write_text)
    if request.command == "status":
        return await _status(owner, write_text)
    return await _audit(request.limit, write_text)


async def _owner_command(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Run one of the sub-commands that act on the owner's data."""
    match request.command:
        case "list" | "status" | "audit":
            return await _read_command(request, owner, write_text)
        case "add" | "change":
            return await _edit_literal(request, owner, read_text, read_secret, write_text, now)
        case "revoke":
            return await _revoke(request, read_text, read_secret, write_text, now)
        case "change-contact":
            return await _change_contact(request, owner, read_text, read_secret, write_text, now)
        case "label-parent" | "label-child":
            return await _label_side(request, owner, read_text, read_secret, write_text, now)
        case "conversations":
            return await _conversations(request, owner, read_text, read_secret, write_text, now)
    raise _RefusedError(f"Subcomando desconocido: {request.command}.")


async def _dispatch(
    request: AdminRequest,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    if not _runs_with_server(request):
        await check_db_available()
    if request.command == "health":
        return await _health(write_text, now)  # counts only: no owner, no PIN
    owner = await _owner()
    if request.command == "forget":
        return await _forget(request, owner, read_text, read_secret, write_text, now)
    if request.command == "archive":
        return await _archive(request, read_text, read_secret, write_text, now)
    if request.command == "export":
        return await _export(request, owner, read_text, read_secret, write_text, now)
    if request.command == "docs":
        return await _docs(request, owner, read_text, read_secret, write_text, now)
    return await _owner_command(request, owner, read_text, read_secret, write_text, now)


def ollama_client() -> httpx.AsyncClient:
    """The HTTP client of one ``iroko-admin docs`` run, its own process (a test swaps it)."""
    return httpx.AsyncClient(timeout=settings.ollama_timeout_s)


async def _docs(
    request: AdminRequest,
    owner: int,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Add, replace, list or remove the owner's documents under the PIN (Plan 0088 D-16)."""

    async def verify_pin() -> bool:
        return await _grant_pin_if_needed(
            required=True, read_secret=read_secret, write_text=write_text
        )

    if _runs_with_server(request):  # the queue: no model client, the server is up
        return await run_queue(
            QueueRequest(
                action=request.action or "queue",
                actor_label=request.actor_label,
                job_id=request.row_id,
                now_job=request.now_job,
                every_job=request.all_jobs,
                rereads=request.rereads,
            ),
            owner=owner,
            read_text=read_text,
            write_text=write_text,
            now=now,
            verify_pin=verify_pin,
            confirm=lambda: _confirm(request, read_text, write_text),
        )

    async with ollama_client() as client:
        return await run_docs(
            DocsRequest(
                action=request.action or "list",
                actor_label=request.actor_label,
                file=request.file,
                title=request.title,
                level=request.level,
                row_id=request.row_id,
            ),
            owner=owner,
            read_text=read_text,
            write_text=write_text,
            now=now,
            verify_pin=verify_pin,
            confirm=lambda: _confirm(request, read_text, write_text),
            client=client,
        )


async def _health(write_text: WriteText, now: str) -> int:
    """Print the database health report (counts only) and the age of the last backup.

    Returns:
        ``1`` when the report counted a fault; an old or missing backup is not one.
    """
    report = await check_health(db.get_conn())
    for line in render_health(report):
        write_text(line)
    write_text(f"Último respaldo: {await _backup_age(now)}")
    return 1 if health_failed(report) else 0


async def _backup_age(now: str) -> str:
    """How long ago the last backup succeeded, in whole days."""
    last = await last_backup_at()
    if last is None:
        return "nunca"
    age = datetime.fromisoformat(now) - last
    if age < timedelta():
        return "fecha no confiable (está en el futuro): revisa el reloj del equipo."
    days = age.days
    return f"hace {days} {'día' if days == 1 else 'días'}"


def _unchecked_line(reason: BackupFailure) -> str:
    """What to say about the check of a repository, once the backup is saved."""
    if reason is BackupFailure.CHECK_FAILED:
        return advice(reason)
    return f"No se pudo terminar la revisión del repositorio ({reason.value}). {advice(reason)}"


async def _backup(write_text: WriteText, now: str) -> int:
    """Save one backup now and check the repository: no PIN (D-5), no migration and no replay.

    The database is saved as it is, whatever its schema, so it can be saved before an update.
    This is the one backup that creates the repository when there is none (D-11), and it says so:
    a repository that appears on another drive must not go unnoticed. It is also the one that has
    restic check the repository; the backup is reported before, so nothing that happens to the
    check hides it.
    """
    saved: list[str] = []

    def tell_saved(snapshot_id: str) -> None:
        saved.append(snapshot_id)
        write_text(f"Respaldo guardado ({snapshot_id[:8]}).")

    write_text(_BACKUP_STARTING)
    await db.open_db(optimize=False)  # nothing is written to it but the instant of the success
    try:
        saving = run_backup(
            now=datetime.fromisoformat(now),
            create_repository=True,
            on_created=lambda: write_text(
                "Se creó un repositorio nuevo en el disco de respaldo: si no lo esperabas, "
                "revisa que sea el disco correcto."
            ),
            on_saved=tell_saved,
            check_repository=True,
        )
        await _announcing_interruption(
            saving, lambda: write_text(_CHECK_INTERRUPTED if saved else _BACKUP_INTERRUPTED)
        )
    except BackupError as exc:
        if saved:
            write_text(_unchecked_line(exc.reason))
        else:
            write_text(f"No se hizo el respaldo ({exc.reason.value}). {advice(exc.reason)}")
        return 1
    finally:
        await db.close_db()
    write_text("Repositorio revisado.")
    return 0


async def _announcing_interruption(work: Awaitable[str], announce: Callable[[], None]) -> str:
    """Await ``work``; on a Ctrl+C say so at once, not only when the step in course ends.

    Raises:
        asyncio.CancelledError: After ``work`` ended, when the command was interrupted.
    """
    running = asyncio.ensure_future(work)
    try:
        await asyncio.wait({running})
    except asyncio.CancelledError:
        announce()
        running.cancel()
        await finish_despite_cancel(running)
        raise
    return running.result()


async def _check_schema(database: Path) -> None:
    """Refuse a database behind the latest schema before it is opened for writing."""
    try:
        version = await asyncio.to_thread(_schema_version, database)
    except sqlite3.Error as exc:
        raise _RefusedError("No se pudo leer la base de datos.") from exc
    if version > db.latest_schema_version():
        raise _RefusedError(
            "La base de datos es de una versión más nueva que este programa: actualiza el "
            "servidor y vuelve a intentarlo."
        )
    if version != db.latest_schema_version():
        raise _RefusedError(
            "La base de datos no está en la última versión: arranca el servidor una vez con "
            "`just run-server`, que la actualiza, y vuelve a intentarlo."
        )


def _schema_version(database: Path) -> int:
    """Read ``PRAGMA user_version`` through a read-only connection (no sidecar, no checkpoint)."""
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    try:
        row = connection.execute("PRAGMA user_version").fetchone()
    finally:
        connection.close()
    return 0 if row is None else int(row[0])


async def _replay_and_warn(write_text: WriteText) -> None:
    """Apply again the deletions a restored backup still holds, and say which ones wait.

    Only with the server off: the server's own start-up does this, and two writers must not.
    """
    # Before anything is read: a deletion a restored backup still holds is applied again.
    await replay_register()
    if waiting := await waiting_deletions():
        write_text(waiting_warning(waiting))
    # The server is off, so no claim is alive: one a crash left would exempt its job from an
    # owner's later deletion of the source it replaces. After the replay, which still needs it.
    # Released even when a line waits: only a RESTRICT key makes a line wait, and no key on
    # ``document_sources`` is one (CASCADE and SET NULL), so a waiting line is never a document's.
    await release_store_claims()


async def run_admin_command(
    request: AdminRequest,
    *,
    read_text: ReadText,
    read_secret: ReadText,
    write_text: WriteText,
    now: str,
) -> int:
    """Run the command against the configured database and return its exit code.

    Args:
        request: The parsed invocation.
        read_text: Prompts for and returns one visible line (values, never an argument).
        read_secret: Prompts for and returns the PIN without echo (``getpass`` in ``main``).
        write_text: Prints one line (this terminal only).
        now: UTC ISO 8601 with microseconds, shared by the operation and its audit row.

    Returns:
        ``0`` on success, ``1`` on a refusal or a cancelled write.
    """
    database = settings.brain_db_path.resolve()
    write_text(f"Base de datos: {database}")
    try:
        if request.command == "restore":  # it may have no database, or half of one
            return await run_restore(
                snapshot=request.snapshot,
                list_only=request.list_only,
                actor_label=request.actor_label,
                now=datetime.fromisoformat(now),
                write_text=write_text,
                confirm=lambda: _confirm(request, read_text, write_text),
                server_answers=_server_answers,
            )
        # Before "there is no database": a restore cut half way may have moved it aside.
        if restore_pending():
            raise _RefusedError(RESTORE_PENDING)
        await remove_leftover_restoring()  # a killed restore leaves data in the clear
        if not database.is_file():
            raise _RefusedError("No existe la base de datos: créala con `just setup-personal`.")
        if request.command == "backup":
            return await _backup(write_text, now)
        await _check_schema(database)
        # Beside the running server, `PRAGMA optimize` may write statistics: not from a second process.
        await db.open_db(optimize=not _runs_with_server(request))
        try:
            if not _runs_with_server(request):
                await _replay_and_warn(write_text)
            return await _dispatch(request, read_text, read_secret, write_text, now)
        finally:
            await db.close_db()
    except (_RefusedError, BrainMemoryError, ValueError) as exc:
        write_text(str(exc))
        return 1


def _server_answers() -> bool:
    """Return whether the server is on: ``/health`` on this machine, probed once (2 s).

    A server that takes the connection and does not answer in time is on. A timeout while
    connecting is not: on Windows that is how a port nobody listens on ends.
    """
    try:
        httpx.get(f"http://127.0.0.1:{settings.server_port}/health", timeout=_PROBE_TIMEOUT_S)
    except httpx.ReadTimeout:
        return True
    except httpx.HTTPError:
        return False
    return True


def _add_docs_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The `docs` sub-command and its actions (Plan 0088 D-16; ``replace``, Plan 0093 D-14)."""
    docs = sub.add_parser("docs", help="agrega, lista o borra los documentos de la titular (PIN)")
    docs_sub = docs.add_subparsers(dest="action", required=True)
    docs_add = docs_sub.add_parser(
        "add",
        help=(
            "agrega un documento: .md, .txt, .csv, .docx, .xlsx, .pdf (también escaneado), "
            ".jpg, .png, audio (.mp3, .m4a, .ogg, .opus, .wav) o video (.mp4, .mov)"
        ),
    )
    docs_add.add_argument("file", type=Path)
    docs_add.add_argument(
        "--title", nargs="+", help="el título (por defecto, el nombre del archivo)"
    )
    docs_add.add_argument("--level", choices=("normal", "sensitive"))
    docs_replace = docs_sub.add_parser(
        "replace",
        help="reemplaza un documento por una versión nueva: conserva título y nivel (PIN)",
    )
    docs_replace.add_argument("row_id", type=int, help="el id del documento que se reemplaza")
    docs_replace.add_argument("file", type=Path)
    docs_sub.add_parser("list", help="lista los documentos (PIN)")
    _add_queue_parsers(docs_sub)
    docs_remove = docs_sub.add_parser("remove", help="borra para siempre un documento (PIN)")
    docs_remove.add_argument("row_id", type=int)
    for docs_action in (docs_add, docs_replace, docs_remove):
        docs_action.add_argument("--dry-run", action="store_true")
        docs_action.add_argument("--actor", nargs="+")


def _add_queue_parsers(docs_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The loading-queue actions of `docs`: they run with the server up (Plan 0093 Task 7)."""
    queue = docs_sub.add_parser(
        "queue", help="la cola de carga: estados y tiempos, sin nombres (sin PIN)"
    )
    queue.add_argument("--now", dest="now_job", type=int, help="lee ya este trabajo (PIN)")
    docs_sub.add_parser("pending", help="los trabajos leídos que esperan revisión (sin PIN)")
    review = docs_sub.add_parser("review", help="revisa y aprueba lo leído (PIN)")
    which = review.add_mutually_exclusive_group()
    which.add_argument("row_id", type=int, nargs="?", help="el número de `docs pending`")
    which.add_argument("--all", dest="all_jobs", action="store_true", help="un lote, un SI")
    which.add_argument("--rereads", action="store_true", help="las re-lecturas, un SI")
    cancel = docs_sub.add_parser("cancel", help="cancela un trabajo de la cola (PIN)")
    cancel.add_argument("row_id", type=int)
    for action in (queue, review, cancel):
        action.add_argument("--dry-run", action="store_true")
        action.add_argument("--actor", nargs="+")


def _parser() -> argparse.ArgumentParser:  # noqa: PLR0915 - one statement per option
    parser = argparse.ArgumentParser(
        prog="iroko-admin",
        description="Administración local del hogar tras el cierre del alta (servidor apagado).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="muestra el pozo, las relaciones y los contactos")
    sub.add_parser("status", help="muestra el estado de las secciones del acta")
    sub.add_parser("health", help="revisa la salud de la base de datos (solo conteos, sin PIN)")
    sub.add_parser("backup", help="respalda ahora en el disco de respaldo (sin PIN)")
    restore = sub.add_parser("restore", help="restaura un respaldo; pide escribir SI (sin PIN)")
    which = restore.add_mutually_exclusive_group()
    which.add_argument("--snapshot", help="el identificador que muestra --list (si no, el último)")
    which.add_argument(
        "--list", action="store_true", dest="list_only", help="muestra los respaldos"
    )
    restore.add_argument("--actor", nargs="+", help="etiqueta de quien administra (para restaurar)")
    audit = sub.add_parser("audit", help="muestra la auditoría (sin valores)")
    audit.add_argument("--limit", type=int, default=50)
    for verb in ("add", "change"):
        edit = sub.add_parser(verb, help=f"{verb} un campo del pozo de la persona titular")
        edit.add_argument("field", nargs="+", help="el id de catálogo del campo")
        edit.add_argument("--dry-run", action="store_true")
        edit.add_argument("--actor", nargs="+", help="etiqueta de quien administra")
    revoke = sub.add_parser("revoke", help="revoca una fila por tipo e id")
    revoke.add_argument("kind", choices=list(_KINDS))
    revoke.add_argument("row_id", type=int)
    revoke.add_argument("--dry-run", action="store_true")
    revoke.add_argument("--actor", nargs="+")
    cc = sub.add_parser("change-contact", help="cambia el teléfono de un contacto por su id")
    cc.add_argument("row_id", type=int)
    cc.add_argument("--dry-run", action="store_true")
    cc.add_argument("--actor", nargs="+")
    for verb, sides, text in (
        (
            "label-parent",
            _LABEL_SIDES["label-parent"],
            "dice si una relación sin lado es la mamá o el papá",
        ),
        ("label-child", _LABEL_SIDES["label-child"], "dice si un hijo o hija es hija o hijo varón"),
    ):
        label = sub.add_parser(verb, help=f"{text} (id de `list`, PIN)")
        label.add_argument("row_id", type=int)
        label.add_argument("side", choices=sides)
        label.add_argument("--dry-run", action="store_true")
        label.add_argument("--actor", nargs="+", help="etiqueta de quien administra")
    conv = sub.add_parser(
        "conversations", help="lista, exporta o borra el registro de conversaciones (PIN)"
    )
    conv.add_argument("action", choices=_CONVERSATION_ACTIONS)
    conv.add_argument("--id", dest="row_id", type=int)
    conv.add_argument("--out", type=Path)
    conv.add_argument("--limit", type=int, default=50)
    conv.add_argument("--dry-run", action="store_true")
    conv.add_argument("--actor", nargs="+")
    forget = sub.add_parser(
        "forget", help="borra para siempre un dato, un turno o una persona (PIN)"
    )
    forget.add_argument("kind", choices=[kind.value for kind in ForgetKind])
    forget.add_argument("row_id", type=int, nargs="?")
    forget.add_argument("--name", nargs="+", help="el nombre de alguien de quien solo se habló")
    forget.add_argument("--dry-run", action="store_true")
    forget.add_argument("--actor", nargs="+")
    export = sub.add_parser(
        "export", help="exporta todo, o todo de una persona, a Markdown y JSON (PIN)"
    )
    export.add_argument("kind", choices=[kind.value for kind in ExportScopeKind])
    export.add_argument("row_id", type=int, nargs="?", help="el id de `list` de la persona")
    export.add_argument("--name", nargs="+", help="el nombre de alguien de quien solo se habló")
    export.add_argument(
        "--out", type=Path, help="otra carpeta, nueva o vacía (por defecto data/exports/)"
    )
    export.add_argument("--dry-run", action="store_true")
    export.add_argument("--actor", nargs="+")
    _add_docs_parser(sub)
    archive = sub.add_parser("archive", help="lista o recupera lo archivado por voz (PIN)")
    archive.add_argument("action", choices=("list", "restore"))
    archive.add_argument("--at", help="el instante del grupo, como lo muestra `archive list`")
    archive.add_argument("--dry-run", action="store_true")
    archive.add_argument("--actor", nargs="+")
    return parser


def _request(args: argparse.Namespace) -> AdminRequest:
    # A restore takes no default name: without one it only finishes a restore left half way.
    unnamed = "" if args.command == "restore" else _DEFAULT_ACTOR
    actor = " ".join(args.actor) if getattr(args, "actor", None) else unnamed
    return AdminRequest(
        command=args.command,
        field=" ".join(args.field) if getattr(args, "field", None) else None,
        kind=getattr(args, "kind", None),
        row_id=getattr(args, "row_id", None),
        limit=getattr(args, "limit", 50),
        dry_run=getattr(args, "dry_run", False),
        actor_label=actor,
        action=getattr(args, "action", None),
        out=getattr(args, "out", None),
        side=getattr(args, "side", None),
        name=" ".join(args.name) if getattr(args, "name", None) else None,
        at=getattr(args, "at", None),
        file=getattr(args, "file", None),
        title=" ".join(args.title) if getattr(args, "title", None) else None,
        level=getattr(args, "level", None),
        now_job=getattr(args, "now_job", None),
        all_jobs=getattr(args, "all_jobs", False),
        rereads=getattr(args, "rereads", False),
        snapshot=getattr(args, "snapshot", None),
        list_only=getattr(args, "list_only", False),
    )


def main() -> None:
    """CLI entrypoint for `iroko-admin`."""
    args = _parser().parse_args()
    request = _request(args)
    if not _runs_with_server(request) and _server_answers():
        print("El servidor está encendido: detén `just run-server` antes de administrar.")  # noqa: T201
        sys.exit(1)
    code = asyncio.run(
        run_admin_command(
            request,
            read_text=input,
            read_secret=getpass.getpass,
            write_text=print,
            now=instant_text(utc_now()),
        )
    )
    sys.exit(code)
