"""Immutable response-planning contracts for the P0.3 chat pilot."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.cognition.models import CognitiveEvent, KnowledgeStatus
from server.spoken_units import render_spoken

if TYPE_CHECKING:
    from server.cognition.identity import ActivePersonContext
    from server.cognition.sensitive_questions import SensitiveQuery

# Semantic upper bound for one conversational turn's text — chat message,
# transcribed voice turn, or visual question. Roughly 4x the longest
# plausible spoken turn and ~700 words typed: comfortably a single turn,
# far below what would waste tokenization and LLM time. The raw ASGI body
# limit in `main.py` is the outer, byte-level bound; this is the semantic
# one. A plain constant, not a `Settings` field: it follows the same
# in-layer convention as `conversation_id`'s `max_length=64`, and Pydantic
# `Field` constraints must be literals.
MAX_TURN_MESSAGE_CHARS = 4000


class TextTurnPayload(BaseModel):
    """Validated text payload carried by one cognitive event."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    message: str = Field(min_length=1, max_length=MAX_TURN_MESSAGE_CHARS)
    conversation_id: str = Field(min_length=1, max_length=64)


class InformationNeed(StrEnum):
    """Closed P0.3 information needs selected without a model."""

    GENERIC_CONVERSATION = "generic_conversation"
    CURRENT_DATE = "current_date"
    CURRENT_TIME = "current_time"
    EXPLICIT_BIRTH_DATE_AGE = "explicit_birth_date_age"
    RELATIONSHIP_OR_PROFILE = "relationship_or_profile"
    PROTECTED_HOUSEHOLD = "protected_household"
    OWN_CHILDREN_LIST = "own_children_list"
    OWN_CHILDREN_COUNT = "own_children_count"
    AMBIGUOUS_DATE_QUERY = "ambiguous_date_query"
    SCENE_DESCRIPTION = "scene_description"
    ACTIVE_IDENTITY = "active_identity"
    BIOMETRIC_ENROLLMENT = "biometric_enrollment"
    # A spoken answer to a memory offer: a closed verb and the offered value (ADR 0021 decision 9).
    MEMORY_ANSWER = "memory_answer"
    # «Ya no me gusta el té» / «no quiero saber más de X»: a taste corrected or a memory set aside
    # by voice, read back and confirmed with the closed answer (Plan 0086, ADR 0032 decision 3).
    MEMORY_CHANGE = "memory_change"
    # «¿Qué sabes de mí?»: the speaker's own profile card read back (Plan 0074, ADR 0026 decision 5).
    PROFILE_SUMMARY = "profile_summary"
    # Whisper doubted the transcript; the turn never reached the controller (Plan 0069 D-11).
    UNCLEAR_SPEECH = "unclear_speech"
    # «¿Qué te conté ayer?»: the owner's diary and own words searched (Plan 0078, ADR 0028).
    RECALL = "recall"
    # «¿Cómo se llaman mis papás?»: the relatives loaded at the alta (ADR 0028 decision 9).
    RELATIVES_NAMES = "relatives_names"
    # «¿Qué remedios tomo?»: the owner's own sensitive data read back by voice (Plan 0079, ADR 0029).
    SENSITIVE_READ = "sensitive_read"
    # A secret value said or asked for («mi clave es 1234»): never kept, never answered (ADR 0029).
    SECRET_VALUE = "secret_value"  # noqa: S105  # pragma: allowlist secret - a need name
    # «¿Qué dice el manual de la lavadora sobre el filtro?»: the owner's documents (Plan 0088).
    DOCUMENT = "document"
    # «Iroko, lee esto»: the text in front of the camera read aloud (Plan 0088 D-17).
    READ_TEXT = "read_text"
    # «¿Cuánto tengo que pagar?» about the paper just read: quoted from it (Plan 0090, ADR 0041).
    PAPER_QUESTION = "paper_question"


class ResponseSource(StrEnum):
    """Origin of a response plan's wording and evidence."""

    DETERMINISTIC = "deterministic"
    LEGACY_TEXT_TURN = "legacy_text_turn"
    CURRENT_PERCEPTION = "current_perception"


class ToolResult(BaseModel):
    """Typed local result available to a response plan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(min_length=1)
    status: KnowledgeStatus
    value: str | int | None = None
    reason: str | None = None


class ResponseClaim(BaseModel):
    """A user-facing claim with an optional supporting deterministic tool."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1)
    status: KnowledgeStatus
    tool_name: str | None = None


class ResponsePlan(BaseModel):
    """Immutable, bounded outcome for one cognitive text event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    need: InformationNeed
    status: KnowledgeStatus
    source: ResponseSource
    response: str = Field(min_length=1)
    emotion: str = "neutral"
    duration_ms: int = Field(default=0, ge=0)
    tool_results: tuple[ToolResult, ...] = ()
    claims: tuple[ResponseClaim, ...] = ()
    # The phrase spoken after the response: a memory offer (ADR 0021 decision 9) or, when no
    # offer is spoken, the pending-topic follow-up (Plan 0084 D-11). Only the classic voice
    # route speaks it, synthesized with the response and never returned in `llm_response`;
    # `stream_response_plan` and chat ignore it.
    offer: str | None = Field(default=None, min_length=1, repr=False)  # carries a value
    # The turn ended with a question the client should listen to once, with a short reply in
    # mind (Plan 0068, D-3). `stream_response_plan` copies it into `done`; the classic route and
    # chat ignore it.
    expects_short_reply: bool = False

    @model_validator(mode="after")
    def _known_claims_require_known_tools(self) -> "ResponsePlan":
        """Reject claims that assert a fact without a known tool result."""
        known_tools = {
            result.tool_name
            for result in self.tool_results
            if result.status is KnowledgeStatus.KNOWN
        }
        for claim in self.claims:
            if claim.status is KnowledgeStatus.KNOWN and claim.tool_name not in known_tools:
                raise ValueError("known claim requires a known tool result")
        return self


@dataclass(frozen=True)
class MemoryAnswerReply:
    """What the memory answerer says back: a fixed phrase, and whether to listen again.

    Lives in the cognitive core so the controller can map it without importing
    ``server.memory`` (ADR 0021 decision 9, Plan 0068 D-4).

    Attributes:
        phrase: The fixed sentence to speak; it never carries a stored value.
        expects_short_reply: ``True`` when the sentence asks a question and the client should
            listen once for a short answer (the retry of Plan 0068).
    """

    phrase: str
    expects_short_reply: bool = False


class ReadingOutcome(StrEnum):
    """How one «lee esto» ended (Plan 0088 D-17)."""

    NO_FRAME = "no_frame"
    FAILED = "failed"
    SECRET = "secret"  # noqa: S105  # pragma: allowlist secret - an outcome name
    READ = "read"


@dataclass(frozen=True)
class ReadingReply:
    """What the text reader says back; ``text`` (hidden from ``repr``) only when it read."""

    outcome: ReadingOutcome
    text: str | None = field(default=None, repr=False)


class KeepOutcome(StrEnum):
    """What the reading keeper did with a turn (Plan 0088 D-17)."""

    NO_SLOT = "no_slot"
    KEPT = "kept"
    NOT_KEPT = "not_kept"


#: The fixed phrases of «Iroko, lee esto» (Plan 0088 D-17), in neutral tuteo.
NOTHING_TO_READ: Final = "No veo nada para leer. Acércalo a la cámara."
COULD_NOT_READ: Final = "No pude leerlo. Acércalo un poco más a la cámara."
READ_SECRET: Final = "Eso tiene una clave o un código; no lo leo en voz alta."  # noqa: S105  # pragma: allowlist secret - a fixed phrase
READ_OFFER: Final = "¿Lo guardo? Dime: sí, guárdalo."
READING_KEPT: Final = "Listo, lo guardé en tus documentos."
#: The fixed phrases of a question about the paper just read (Plan 0090, ADR 0041 decisions 4-5).
PAPER_ANSWER_OPENING: Final = "Según el papel:"
NOT_IN_PAPER: Final = "Eso no aparece en lo que leí."
PAPER_NEEDS_IDENTITY: Final = (
    "Solo puedo leértelo; para responder sobre el papel necesito reconocerte."
)
PAPER_NOT_INTERPRETED: Final = (
    "Eso no lo puedo interpretar. Te puedo leer lo que dice; para entenderlo, pregúntale a tu "
    "médico."
)
#: Spoken when a recall question finds nothing it may say (ADR 0028 decisions 4 and 8).
NO_MEMORY: Final = "No me acuerdo de eso."
#: What a strong document cue hears when nothing qualified, and what any failure answers (D-14).
NOT_IN_DOCUMENTS: Final = "No lo encuentro en tus documentos."
#: What the owner alone hears for a ``sensitive`` title said with no cue (ADR 0044 decision 3): it
#: names no title.
DOCUMENT_RESERVED: Final = (
    "Eso está en un documento reservado. Pregúntamelo diciendo «según mis documentos»."
)
#: The closed phrases of a faithful document answer (Plan 0092, ADR 0043 decision 5), in neutral
#: tuteo. ``{title}`` is the document's title, ``{page}`` its page phrase.
DOCUMENT_ACCORDING_TO: Final = "Según {title}{page}:"
#: The document's date after its title: «Según {title}, del 3 de marzo de 2026, página 4:» (D-14).
DOCUMENT_DATE: Final = ", del {date}"
#: When several titles hold the name the question said and no number or date picked one (D-25).
DOCUMENT_ALIKE_ACCORDING_TO: Final = "Tengo {count} con ese nombre; según {title}{page}:"
DOCUMENT_ALIKE_TOO_LONG: Final = (
    "Tengo {count} con ese nombre; es largo; según {title}{page}, {start}"
)
DOCUMENT_PAGE: Final = ", página {number}"
DOCUMENT_PAGE_RANGE: Final = ", páginas {first} a {last}"
DOCUMENT_NO_SENTENCE: Final = "Encontré {title}, pero no una frase que responda eso."
#: «y en otra parte:», or «y en otra parte, página 9:» when that page is not the opener's.
DOCUMENT_OTHER_PART: Final = "y en otra parte{page}:"
DOCUMENT_TOO_LONG: Final = "Es largo; según {title}{page}, {start}"
#: A too-long answer whose text holds a negation or an exception quotes nothing: its permissive half
#: would be heard without the exception. Only the title and the page are spoken (final review F6).
DOCUMENT_TOO_LONG_EXCEPTION: Final = "Es largo y tiene una excepción; revisa {title}{page}."
#: Ends a long answer that has no page to point to.
DOCUMENT_CHECK_ORIGINAL: Final = "Para el resto, revisa el original."
#: The outline of a document (Plan 0092 Task 14, ADR 0043 decision 5): «Estos son los temas de
#: {title}: A, B y C.», «A, B, C y más» when the 220 characters cut it, a scan's first line with
#: its page.
DOCUMENT_OUTLINE: Final = "Estos son los temas de {title}: {topics}"
DOCUMENT_OUTLINE_MORE: Final = "y más"
DOCUMENT_OUTLINE_AND: Final = "y"
DOCUMENT_OUTLINE_PAGE: Final = "{line} (página {number})"
#: «¿Qué documentos tienes?» (Plan 0093 D-26): «Tienes 7 documentos: A; B; y 2 más; pregúntame por
#: un nombre o un tema.» ``{titles}`` is empty or «: A; B»; the fixed phrase when none is readable.
DOCUMENT_LISTING: Final = "Tienes {count} {noun}{titles}; pregúntame por un nombre o un tema."
DOCUMENT_LISTING_ONE: Final = "documento"
DOCUMENT_LISTING_MANY: Final = "documentos"
DOCUMENT_LISTING_MORE: Final = "y {more} más"
DOCUMENT_LISTING_NONE: Final = "No tengo documentos tuyos para contarte."
#: «¿Cuál fue mi último examen?» (Plan 0096, ADR 0044 decision 4): the newest by its document date
#: («, del 3 de marzo de 2026»), and what is said when none of that kind has one.
DOCUMENT_NEWEST: Final = "El más reciente es {title}{date}."
DOCUMENT_NEWEST_UNDATED: Final = "Tengo documentos de ese tipo, pero ninguno dice su fecha."
#: A pending topic that names the relative just asked about (Plan 0096, ADR 0044 decision 5).
PERSON_PENDING: Final = "Tienes pendiente: {topic}."
#: A result of an exam and the range printed on its own line (Plan 0096, ADR 0044 decision 6). It is
#: never followed by a judgment: the robot does not say good, bad, high or low.
EXAM_RESULT: Final = "{name}: {value} {unit}"
EXAM_RANGE: Final = "; el examen indica {range}"
EXAM_RANGE_BETWEEN: Final = "de {low} a {high}"
EXAM_RANGE_UP_TO: Final = "hasta {limit}"
EXAM_RANGE_BELOW: Final = "menos de {limit}"
EXAM_RANGE_ABOVE: Final = "más de {limit}"
#: The doubtful reading (ADR 0043 decision 5), a sentence of its own after the answer.
DOCUMENT_DOUBTFUL: Final = "Esa parte la leí con dificultad; revisa el original{page}."
#: Spoken when the alta loaded no relative of the kind asked about (ADR 0028 decision 9).
NOT_REGISTERED: Final = "No tengo registrado eso."


@dataclass(frozen=True)
class DocumentReply:
    """What the document answerer says back to the controller (Plan 0088 D-14, D-15).

    Lives in the cognitive core so the controller maps it without importing ``server.memory``.
    Hidden from ``repr``: ``text`` carries the owner's documents.

    Attributes:
        text: The spoken answer; ``None`` when nothing qualified (the controller decides by the
            cue's strength), or the fixed phrase when the audit or the search failed.
        denied: ``True`` when the pre-check or the policy refused; answered like a stranger.
        found: ``True`` when *text* was worded from found sections.
        scope_found: ``False`` when the cue named a document the owner has none of: a weak cue
            then converses.
        source_id: The one document the answer came from, when it came from exactly one (the
            route keeps it for «¿y qué dice el informe sobre …?», Plan 0093 D-27); an id, never a
            text.
    """

    text: str | None = field(repr=False)
    denied: bool = False
    found: bool = False
    scope_found: bool = True
    source_id: int | None = None


@dataclass(frozen=True)
class RecallReply:
    """What the recall answerer says back to the controller (Plan 0078, ADR 0028).

    Lives in the cognitive core so the controller can map it without importing
    ``server.memory``. Hidden from ``repr``: ``text`` carries the owner's memories.

    Attributes:
        text: The spoken answer; ``None`` when nothing qualified (the controller decides by the
            cue's strength), or the fixed ``NO_MEMORY`` when the audit or the search failed.
        denied: ``True`` when the pre-check or the policy refused; answered like a stranger.
        found: ``True`` when *text* was worded from found memories.
    """

    text: str | None = field(repr=False)
    denied: bool = False
    found: bool = False


@dataclass(frozen=True)
class ProfileSummaryReply:
    """What the profile summarizer says back to the controller (Plan 0074, ADR 0026 decision 5).

    Lives in the cognitive core so the controller can map it without importing
    ``server.memory``. Hidden from ``repr``: ``text`` carries stored values.

    Attributes:
        text: The spoken summary, or ``None`` when the read failed (the audit or the database).
        denied: ``True`` when the policy or the pre-check refused; the controller then answers
            exactly as it does for a stranger, so a refusal cannot be told apart from one.
    """

    text: str | None = field(repr=False)
    denied: bool = False


#: Spoken when a child's or relative's birth date is not registered (Plan 0079, D-6 and Ruling 15).
NO_BIRTH_DATE: Final = "No tengo registrada su fecha."
#: Spoken to the owner when a second face is in view of a sensitive question (Plan 0079, D-6).
NOT_ALONE: Final = "Te lo digo cuando estemos solos."
#: Spoken when a security question reaches the owner by face alone and the voice is worth a retry.
SECURITY_VOICE_RETRY: Final = (
    "No reconocí bien tu voz. Pregúntamelo de nuevo con una frase completa."
)
#: Spoken for a stated or asked secret value: it is neither kept nor repeated (ADR 0029).
SECRET_REFUSAL: Final = "Las claves y los códigos no los guardo ni los repito."  # noqa: S105  # pragma: allowlist secret - a spoken phrase


class SensitiveOutcome(StrEnum):
    """How one sensitive read ended; also the ``outcome`` of its log line (Plan 0079, D-12)."""

    ANSWERED = "answered"
    NOT_ALONE = "not_alone"
    RETRY_VOICE = "retry_voice"
    DENIED = "denied"
    NOT_REGISTERED = "not_registered"
    UNAVAILABLE = "unavailable"
    NOT_HOUSEHOLD = "not_household"


@dataclass(frozen=True)
class SensitiveReply:
    """What the sensitive reader says back to the controller (Plan 0079, ADR 0029).

    Lives in the cognitive core so the controller can map it without importing
    ``server.memory``. Hidden from ``repr``: ``text`` carries the owner's stored values.

    Attributes:
        outcome: How the read ended; the controller picks the fixed phrase of every outcome but
            ``ANSWERED``.
        text: The spoken answer for ``ANSWERED``; ``NO_BIRTH_DATE`` for a not-registered birth
            date; ``None`` otherwise.
    """

    outcome: SensitiveOutcome
    text: str | None = field(default=None, repr=False)


#: Reads the owner's own sensitive data for a recognized question (Plan 0079): it owns the audience
#: check, the level, the consent, the policy, the audit row and the wording, and never raises.
#: ``faces`` and the voice check are the route's business, so the route binds them.
type SensitiveReader = Callable[
    [ActivePersonContext, SensitiveQuery, CognitiveEvent[TextTurnPayload]],
    Awaitable[SensitiveReply],
]

#: What the opt-in spoken-text log shows instead of a profile summary: the summary carries stored
#: values, so it is spoken to the person and recorded nowhere (Plan 0074, decision D-8).
PROFILE_SUMMARY_LOGGED_TEXT = "«resumen del perfil»"
#: The same for a recall answer and a relatives answer: they carry memories and names (Plan 0078
#: D-11).
RECALL_LOGGED_TEXT = "[recuerdo leído]"
RELATIVES_LOGGED_TEXT = "[parientes leídos]"
#: Replaces the robot's answer to a sensitive read in the conversation record and the opt-in spoken
#: log (Plan 0079, D-8): the answer carries the owner's stored values.
SENSITIVE_RECORDED_TEXT: Final = "[dato sensible leído]"
#: Replace a document answer and a camera reading in the conversation record and the opt-in spoken
#: log (Plan 0088 D-18): no section or read text enters the record, the diary or an export.
DOCUMENT_RECORDED_TEXT: Final = "[respuesta de un documento]"
READING_RECORDED_TEXT: Final = "[texto leído por la cámara]"
#: Replaces an answer about the paper just read (Plan 0090, ADR 0041 decision 3): it quotes the
#: paper, which enters no record, diary or export.
PAPER_RECORDED_TEXT: Final = "[respuesta del papel leído]"
#: Replaces a described scene in the conversation record (Plan 0089 D-5): the description is
#: current perception, not something the owner told, so it enters no record, diary or export.
SCENE_RECORDED_TEXT: Final = "[escena descrita por la cámara]"
#: Replaces the heard words of a secret turn in the conversation record (Plan 0079, D-8).
SECRET_RECORDED_TEXT: Final = "[dato de seguridad omitido]"  # noqa: S105  # pragma: allowlist secret - a marker


_LOGGED_MARKERS: Final[Mapping[InformationNeed, str]] = MappingProxyType(
    {
        InformationNeed.PROFILE_SUMMARY: PROFILE_SUMMARY_LOGGED_TEXT,
        InformationNeed.RECALL: RECALL_LOGGED_TEXT,
        InformationNeed.DOCUMENT: DOCUMENT_RECORDED_TEXT,
        InformationNeed.READ_TEXT: READING_RECORDED_TEXT,
        InformationNeed.PAPER_QUESTION: PAPER_RECORDED_TEXT,
        InformationNeed.RELATIVES_NAMES: RELATIVES_LOGGED_TEXT,
        InformationNeed.SENSITIVE_READ: SENSITIVE_RECORDED_TEXT,
    }
)


def spoken_log_text(plan: ResponsePlan) -> str | None:
    """Return what the spoken-text log may show instead of the plan's response, if anything.

    Args:
        plan: The plan about to be spoken.

    Returns:
        A fixed marker for a known profile summary, recall answer, relatives answer or sensitive
        read (their text carries stored values), or a described scene (what the camera saw,
        Plan 0089 review); ``None`` when the response itself may be logged: every fixed phrase,
        a refusal included.
    """
    if _is_described_scene(plan):
        return SCENE_RECORDED_TEXT
    if plan.status is not KnowledgeStatus.KNOWN:
        return None
    return _LOGGED_MARKERS.get(plan.need)


#: The needs whose known answer quotes a document or a paper, so its units are spoken in words.
_SPOKEN_IN_WORDS: Final = frozenset({InformationNeed.DOCUMENT, InformationNeed.PAPER_QUESTION})


def spoken_text(plan: ResponsePlan) -> str:
    """Return the string the voice speaks for *plan* (Plan 0092, ADR 0043 decision 5).

    Args:
        plan: The plan about to be spoken.

    Returns:
        The response with its units and abbreviations in words («500 mg c/8 h VO» as «quinientos
        miligramos cada ocho horas por vía oral») for a known document or paper answer; the
        response as it is for every other plan. Only what is synthesized changes: the plan's
        response, the text sent to the client and the transcript stay as written.
    """
    if plan.status is KnowledgeStatus.KNOWN and plan.need in _SPOKEN_IN_WORDS:
        return render_spoken(plan.response)
    return plan.response


#: The needs whose answer carries a document's or a paper's text: always recorded as a marker.
_TEXT_REPLACING_MARKERS: Final[Mapping[InformationNeed, str]] = MappingProxyType(
    {
        InformationNeed.DOCUMENT: DOCUMENT_RECORDED_TEXT,
        InformationNeed.READ_TEXT: READING_RECORDED_TEXT,
        InformationNeed.PAPER_QUESTION: PAPER_RECORDED_TEXT,
    }
)


def recorded_exchange(plan: ResponsePlan, heard: str) -> tuple[str, str]:
    """Return the pair the conversation record keeps for one turn (Plan 0079, D-8).

    A secret turn keeps a marker instead of the heard words, since the speaker may have said the
    value; a known sensitive read keeps a marker instead of the answer, which carries stored
    values; a described scene keeps a marker instead of the description (Plan 0089, D-5). Every
    other turn, the fixed scene phrases included, is recorded as it happened.

    Args:
        plan: The plan the turn was answered with.
        heard: What the speaker said, as transcribed.

    Returns:
        ``(heard, spoken)`` to record, with the markers applied.
    """
    if plan.need is InformationNeed.SECRET_VALUE:
        return SECRET_RECORDED_TEXT, plan.response
    if plan.need is InformationNeed.SENSITIVE_READ and plan.status is KnowledgeStatus.KNOWN:
        return heard, SENSITIVE_RECORDED_TEXT
    if (marker := _TEXT_REPLACING_MARKERS.get(plan.need)) is not None:
        return heard, marker
    if _is_described_scene(plan):
        return heard, SCENE_RECORDED_TEXT
    return heard, plan.response


def _is_described_scene(plan: ResponsePlan) -> bool:
    """Tell a scene the camera described from the fixed excuse of a scene that failed."""
    return (
        plan.need is InformationNeed.SCENE_DESCRIPTION
        and plan.source is ResponseSource.CURRENT_PERCEPTION
        and plan.response != SCENE_FAILED_PHRASE
    )


class SceneDescriptionRequest(BaseModel):
    """Capability request: only a camera-capable adapter may fulfill this.

    Returned by the controller instead of a closed ``ResponsePlan`` so that
    non-camera channels (chat, streaming) can safely translate it into a
    fixed unavailable plan without ever reading a frame or calling the VLM.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    need: Literal[InformationNeed.SCENE_DESCRIPTION] = InformationNeed.SCENE_DESCRIPTION


def current_perception_plan(description: str) -> ResponsePlan:
    """Build the response plan for a grounded scene description.

    The VLM's description goes directly to speech — never through the
    textual LLM — so this carries `source=CURRENT_PERCEPTION` rather than
    `DETERMINISTIC` or `LEGACY_TEXT_TURN`: current perception is not
    household truth (`KnowledgeStatus.UNKNOWN`), it is what the camera saw
    right now.
    """
    return ResponsePlan(
        need=InformationNeed.SCENE_DESCRIPTION,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.CURRENT_PERCEPTION,
        response=description,
    )


#: Spoken when Whisper doubted what it heard (Plan 0069 D-11), in neutral tuteo.
UNCLEAR_SPEECH_PHRASE = "No te entendí bien. ¿Me lo repites?"


def unclear_speech_plan(*, expects_short_reply: bool) -> ResponsePlan:
    """Build the fixed reply for a transcript Whisper doubted.

    Nothing is decided from the doubtful text: no controller, no write, no grant.

    Args:
        expects_short_reply: The request was a short reply (reply mode); the stream then
            listens in reply mode once more, so an answer heard badly is asked for again.

    Returns:
        A deterministic plan that asks the person to repeat.
    """
    return ResponsePlan(
        need=InformationNeed.UNCLEAR_SPEECH,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=UNCLEAR_SPEECH_PHRASE,
        expects_short_reply=expects_short_reply,
    )


#: Spoken when the VLM failed or timed out on a scene turn, by the classic and the streaming route
#: alike (Plan 0089 D-4).
SCENE_FAILED_PHRASE: Final = "Perdón, ahora mismo no pude ver la escena."


def scene_failed_plan() -> ResponsePlan:
    """Build the fixed spoken excuse for a scene turn whose VLM call failed (no second LLM).

    Shared by the classic ``/vision/respond`` route and the streaming scene turn, so a blind turn
    speaks one text on both. It carries no perception, so the record keeps it verbatim.
    """
    return ResponsePlan(
        need=InformationNeed.SCENE_DESCRIPTION,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.CURRENT_PERCEPTION,
        response=SCENE_FAILED_PHRASE,
    )


def scene_unavailable_plan() -> ResponsePlan:
    """Build the fixed response for a scene request this channel cannot fulfill.

    Used by every channel that cannot complete the camera round-trip: vision
    disabled, or a channel (streaming, chat) that has no second-round frame
    upload at all. Never reads a frame or calls the VLM.
    """
    return ResponsePlan(
        need=InformationNeed.SCENE_DESCRIPTION,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.DETERMINISTIC,
        response="Ahora mismo no puedo mirar desde este canal.",
    )
