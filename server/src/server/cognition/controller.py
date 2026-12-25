"""Small sequential cognitive controller for the P0.3 chat pilot."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
import re
from typing import TYPE_CHECKING

from server.cognition.authorization import (
    AuthorizationRequest,
    ConsentStatus,
    DataSensitivity,
    DataVisibility,
    evaluate_authorization,
)
from server.cognition.calendar_tools import (
    calculate_age,
    get_current_date,
    get_current_time,
    spoken_time,
)
from server.cognition.clock import household_now
from server.cognition.document_cues import (
    DocumentCue,
    PaperAsk,
    asks_a_question,
    classify_document_cue,
    classify_paper_question,
    is_keep_phrase,
    uncued_cue,
)
from server.cognition.family_sides import Side, SidedNames, SideGroup
from server.cognition.household_request import names_someone_known, requests_data_of_a_name
from server.cognition.identity import ActivePersonContext, ActivePersonStatus, HouseholdRole
from server.cognition.intent_resolution import (
    IntentResolution,
    MemoryAnswer,
    parse_memory_answer,
    resolve_information_need,
)
from server.cognition.memory_change import MemoryChange, parse_memory_change
from server.cognition.models import (
    AuthorizationAction,
    AuthorizationDecision,
    AuthorizationStatus,
    CognitiveEvent,
    Confidence,
    ConfidenceBasis,
    KnowledgeStatus,
)
from server.cognition.recall_cues import (
    CueStrength,
    RecallCue,
    asked_relative,
    classify_recall_cue,
    relation_of,
)
from server.cognition.relatives_answers import (
    CHILDREN_LIST_SENTENCE,
    relatives_sentence,
    sided_sentence,
)
from server.cognition.response_plan import (
    COULD_NOT_READ,
    DOCUMENT_RESERVED,
    NO_MEMORY,
    NOT_ALONE,
    NOT_IN_DOCUMENTS,
    NOT_REGISTERED,
    NOTHING_TO_READ,
    READ_OFFER,
    READ_SECRET,
    READING_KEPT,
    SECRET_REFUSAL,
    SECURITY_VOICE_RETRY,
    DocumentReply,
    InformationNeed,
    KeepOutcome,
    MemoryAnswerReply,
    ProfileSummaryReply,
    ReadingOutcome,
    ReadingReply,
    RecallReply,
    ResponseClaim,
    ResponsePlan,
    ResponseSource,
    SceneDescriptionRequest,
    SensitiveOutcome,
    SensitiveReply,
    TextTurnPayload,
    ToolResult,
    unclear_speech_plan,
)
from server.cognition.sensitive_answers import spanish_join
from server.cognition.sensitive_questions import classify_sensitive_question
from server.cognition.spoken_dates import spoken_date
from server.secret_values import secret_kind

if TYPE_CHECKING:
    from datetime import date, datetime
    from uuid import UUID

    from server.cognition.household_tools import HouseholdKnowledgeTools, HouseholdToolResult
    from server.cognition.response_plan import SensitiveReader
    from server.text_turn import TextTurnResult

logger = logging.getLogger(__name__)

type LegacyTextTurn = Callable[[str, str], Awaitable[TextTurnResult]]
type ActivePersonResolver = Callable[
    [CognitiveEvent[TextTurnPayload]], Awaitable[ActivePersonContext]
]
type PolicyEvaluator = Callable[[AuthorizationRequest], AuthorizationDecision]
type AuditWriter = Callable[[AuthorizationRequest, AuthorizationDecision], Awaitable[None]]
type ConsentResolver = Callable[
    [CognitiveEvent[TextTurnPayload], ActivePersonContext], Awaitable[ConsentStatus]
]
#: Called with the message, and with each of ``recall=True``, ``sensitive=True`` and
#: ``secrets=True`` only when its collaborator is wired (the bare call stays today's).
type IntentResolver = Callable[..., IntentResolution]
#: Resolves a spoken answer to a memory offer for an actor already resolved from face and voice
#: (ADR 0021 decision 9). Only the voice routes inject one; it returns the fixed reply (a phrase
#: and whether to listen again, Plan 0068), or ``None`` so the turn falls through to ordinary
#: generation, byte for byte.
type MemoryAnswerer = Callable[
    [MemoryAnswer, ActivePersonContext, CognitiveEvent[TextTurnPayload]],
    Awaitable[MemoryAnswerReply | None],
]
#: Reads a spoken change of a memory back (Plan 0086 D-5) for an actor already observed. Only the
#: voice routes inject one; it returns the fixed read-back (or a fixed refusal), or ``None`` so the
#: turn falls through to ordinary generation, byte for byte.
type MemoryChanger = Callable[
    [MemoryChange, ActivePersonContext, CognitiveEvent[TextTurnPayload]],
    Awaitable[MemoryAnswerReply | None],
]
#: Reads the speaker's own profile card for «¿qué sabes de mí?» (Plan 0074, ADR 0026 decision 5).
#: Only the voice routes inject one; it owns the policy and the audit row and never raises.
type ProfileSummarizer = Callable[
    [ActivePersonContext, CognitiveEvent[TextTurnPayload]], Awaitable[ProfileSummaryReply]
]
#: Answers a recall question (Plan 0078, ADR 0028): it owns the policy, the audit row, the search
#: and the wording, and never raises. Only the voice routes inject one, with RECALL_ENABLED on.
type RecallAnswerer = Callable[
    [ActivePersonContext, RecallCue, CognitiveEvent[TextTurnPayload]], Awaitable[RecallReply]
]
#: Tells what the owner told about the one relative just named (Plan 0096, ADR 0044): the actor,
#: the name and the word they were asked with when they are the only one. It never raises.
type PersonContext = Callable[
    [ActivePersonContext, str, str | None, CognitiveEvent[TextTurnPayload]], Awaitable[str | None]
]
#: Answers a document question (Plan 0088, ADR 0034): it owns the policy, the audit row, the title
#: step, the search and the wording, and never raises. Only the voice routes inject one, with
#: DOCUMENTS_ENABLED on; they bind the turn's face reason.
type DocumentAnswerer = Callable[
    [ActivePersonContext, DocumentCue, CognitiveEvent[TextTurnPayload]], Awaitable[DocumentReply]
]
#: Finds the held title a question names with no cue (Plan 0093 D-28): called only for the identified
#: speaker, it compares the titles that speaker may hear at this turn's levels and answers the cue,
#: or ``None``. The titles go nowhere else. Only the voice routes inject one, with the answerer.
type HeldTitleFinder = Callable[
    [ActivePersonContext, CognitiveEvent[TextTurnPayload]], Awaitable[DocumentCue | None]
]
#: Tells by the words alone whether a question may name a held title (Plan 0093 D-28), before the
#: face and the voice are judged: one read of the store, as the household names are compared.
type HeldTitleHint = Callable[[str], Awaitable[bool]]
#: Tells whether a question with no cue names a ``sensitive`` title the identified speaker may hear at
#: this turn's levels (Plan 0096, ADR 0044 decision 3). It gives no title and never raises.
type ReservedTitle = Callable[
    [ActivePersonContext, CognitiveEvent[TextTurnPayload]], Awaitable[bool]
]
#: Reads the text in the turn's camera frame (Plan 0088 D-17); the route binds the frame, the VLM
#: and the slot, and it never raises.
type TextReader = Callable[[CognitiveEvent[TextTurnPayload]], Awaitable[ReadingReply]]
#: Takes or empties the waiting reading on every turn (``True`` when the turn is «sí, guárdalo»):
#: kept for the owner's face, emptied otherwise (Plan 0088 D-17). It never raises.
type ReadingKeeper = Callable[[CognitiveEvent[TextTurnPayload], bool], Awaitable[KeepOutcome]]
#: Answers a closed question about the paper just read (Plan 0090, ADR 0041): the route binds the
#: slot and the speaker; ``None`` when no paper waits, so the turn is today's. It never raises.
type PaperAnswerer = Callable[[CognitiveEvent[TextTurnPayload], PaperAsk], Awaitable[str | None]]
#: The household's stored names and aliases (Plan 0077). It never raises: a store failure is an
#: empty set, and the turn stays conversation, where the model holds no stored household value.
type HouseholdNameReader = Callable[[], Awaitable[frozenset[str]]]
type ControllerDecision = ResponsePlan | SceneDescriptionRequest | None

_BIOMETRIC_ENROLLMENT_RESPONSE = (
    "Todavía no puedo registrar rostros: hace falta administración local y consentimiento."
)
_ACTIVE_IDENTITY_UNKNOWN_RESPONSE = "Todavía no puedo confirmar quién eres."
# One phrase for a stranger and for an identified person the policy refused: no oracle (ADR 0026).
_PROFILE_SUMMARY_UNKNOWN_RESPONSE = (
    "Todavía no puedo confirmar quién eres para contarte lo que sé de ti."
)
# Reserved for an audit or database failure, which is not a refusal.
_PROFILE_SUMMARY_UNAVAILABLE_RESPONSE = (
    "Ahora no puedo revisar lo que sé de ti. Inténtalo de nuevo en un rato."
)

_ISO_DATE_PATTERN = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_HOUSEHOLD_READERS = frozenset({HouseholdRole.OWNER, HouseholdRole.ADULT})


def _may_read_the_household(actor: ActivePersonContext) -> bool:
    """Whether the policy could let this actor read household data (`_evaluate_public_read`)."""
    return actor.status is ActivePersonStatus.IDENTIFIED and actor.role in _HOUSEHOLD_READERS


async def _unknown_active_person(event: CognitiveEvent[TextTurnPayload]) -> ActivePersonContext:
    """Build the safe public actor without deriving identity from HTTP input."""
    return ActivePersonContext(
        person_id=None,
        display_name=None,
        status=ActivePersonStatus.UNKNOWN,
        confidence=Confidence(
            score=0.0,
            basis=ConfidenceBasis.NOT_APPLICABLE,
            calibrated=False,
            reason="No trusted active-person evidence",
        ),
        role=HouseholdRole.UNKNOWN,
        evidence=(),
        resolved_at=event.occurred_at,
    )


async def _discard_audit(
    _request: AuthorizationRequest,
    _decision: AuthorizationDecision,
) -> None:
    """Keep isolated controller tests free of persistence unless they inject it."""


async def _not_required_consent(
    _event: CognitiveEvent[TextTurnPayload],
    _actor: ActivePersonContext,
) -> ConsentStatus:
    """Keep public adapters unable to manufacture trusted scoped consent."""
    return ConsentStatus.NOT_REQUIRED


class CognitiveController:
    """Coordinate the closed deterministic branches before legacy generation."""

    def __init__(
        self,
        *,
        today: Callable[[], date],
        now: Callable[[], datetime] = household_now,
        legacy_turn: LegacyTextTurn,
        active_person_resolver: ActivePersonResolver = _unknown_active_person,
        observed_person_resolver: ActivePersonResolver = _unknown_active_person,
        policy_evaluator: PolicyEvaluator = evaluate_authorization,
        audit_writer: AuditWriter = _discard_audit,
        household_tools: HouseholdKnowledgeTools | None = None,
        consent_resolver: ConsentResolver = _not_required_consent,
        intent_resolver: IntentResolver = resolve_information_need,
        memory_answerer: MemoryAnswerer | None = None,
        memory_changer: MemoryChanger | None = None,
        profile_summarizer: ProfileSummarizer | None = None,
        household_names: HouseholdNameReader | None = None,
        recall_answerer: RecallAnswerer | None = None,
        person_context: PersonContext | None = None,
        sensitive_reader: SensitiveReader | None = None,
        secret_guard: bool = False,
        alta_read: bool = False,
        occurred_time: bool = False,
        document_answerer: DocumentAnswerer | None = None,
        held_title_finder: HeldTitleFinder | None = None,
        held_title_hint: HeldTitleHint | None = None,
        uncued_documents: bool = False,
        reserved_title: ReservedTitle | None = None,
        text_reader: TextReader | None = None,
        reading_keeper: ReadingKeeper | None = None,
        paper_answerer: PaperAnswerer | None = None,
    ) -> None:
        """Create a controller with injected calendar and legacy-generation seams.

        Args:
            today: Local date boundary owned by the adapter composition root.
            now: The household's clock, read once when the time is asked.
            legacy_turn: Existing generic text-turn service for safe fallback.
            active_person_resolver: Trusted internal active-person boundary that may
                spend a one-use grant; awaited only by the branch that reads data.
            observed_person_resolver: The same actor seen from the evidence already on
                the request, without spending any grant (ADR-0015); used by the
                branches that read nothing. Defaults to the public unknown actor.
            policy_evaluator: Pure deterministic authorization evaluator.
            audit_writer: Local safe-audit boundary for protected decisions.
            household_tools: Optional closed P0.5-B2 family-tool collaborator.
            consent_resolver: Trusted internal scoped-consent boundary.
            intent_resolver: Pure, typed P0-C5 Spanish intent resolver.
            memory_answerer: The answer to a memory offer (ADR 0021 decision 9); injected
                only by the voice routes with the candidate kill-switch on. When absent an
                answer-shaped message is ordinary conversation.
            memory_changer: Reads back a spoken correction or archive of a memory (Plan 0086);
                injected only by the voice routes with memory on. When absent the change grammar
                never runs and such a message is ordinary conversation, byte for byte.
            profile_summarizer: Reads the speaker's profile card for «¿qué sabes de mí?»
                (Plan 0074); injected only by the voice routes with the card switch on. When
                absent the question is ordinary conversation, byte for byte.
            household_names: Reads the household's stored names, so that «¿Cuándo nació
                <name>?» from the owner or an adult takes the protected path (Plan 0077). When
                absent such a question is ordinary conversation.
            recall_answerer: Answers «¿qué te conté ayer?» from the owner's diary (Plan 0078);
                injected only by the voice routes with the recall switch on. When absent the
                recall and relatives rules never run, so every message resolves as before.
            person_context: Adds what the owner told about a relative after the fixed sentence
                that names exactly one (Plan 0096); when absent the sentence stands alone.
            sensitive_reader: Reads the owner's own sensitive data for a recognized question
                (Plan 0079); injected only by the voice routes with the read switch on. When
                absent such a question is ordinary conversation, byte for byte.
            secret_guard: Whether a stated or asked secret value hears a fixed refusal, with no
                model call and no actor (Plan 0079). Off, a secret is ordinary conversation.
            alta_read: Whether the sensitive reader also answers the rest of the alta (Plan
                0082): the contacts, devices, mobility, hearing, vision, coverage, dwelling and
                «vive solo». It does nothing without ``sensitive_reader``.
            occurred_time: Whether a recall question reads with the occurred time on (Plan 0083):
                years and seasons as windows, the usted forms as cues. It does nothing without
                ``recall_answerer``.
            document_answerer: Answers «¿qué dice el manual de la lavadora sobre el filtro?» from
                the owner's documents (Plan 0088); injected only by the voice routes with the
                documents switch on. When absent the document rule never runs, byte for byte.
            held_title_finder: Recognises a question that names a held document title with no cue
                (Plan 0093 D-28); injected with ``document_answerer``. When absent no title is
                ever compared.
            held_title_hint: Compares the titles by text before the face and the voice are
                judged, so a question that names none costs no identity; when absent the finder
                alone decides.
            uncued_documents: Whether a question that every branch left as ordinary conversation
                is asked of the ``document_answerer`` last, with no cue (Plan 0096, ADR 0044). It
                does nothing without that answerer; off, no such question is asked.
            reserved_title: Tells that such a question names a ``sensitive`` title, so the fixed
                phrase answers and nothing is searched; when absent none is compared.
            text_reader: Reads aloud the text in the turn's frame for «lee esto» (Plan 0088
                D-17); injected only with the documents, vision and face-authentication switches
                on. When absent the reading phrases are ordinary conversation.
            reading_keeper: Keeps the waiting reading on «sí, guárdalo», or empties it on any
                other turn (Plan 0088 D-17); injected with ``text_reader``.
            paper_answerer: Answers a closed question about the paper just read (Plan 0090);
                injected with ``text_reader``. When absent those questions are ordinary
                conversation, byte for byte.
        """
        self._today = today
        self._now = now
        self._legacy_turn = legacy_turn
        self._active_person_resolver = active_person_resolver
        self._observed_person_resolver = observed_person_resolver
        self._policy_evaluator = policy_evaluator
        self._audit_writer = audit_writer
        self._household_tools = household_tools
        self._consent_resolver = consent_resolver
        self._intent_resolver = intent_resolver
        self._memory_answerer = memory_answerer
        self._memory_changer = memory_changer
        self._profile_summarizer = profile_summarizer
        self._household_names = household_names
        self._recall_answerer = recall_answerer
        self._person_context = person_context
        # One context per event (the classic route decides twice).
        self._contexts: dict[UUID, str | None] = {}
        self._sensitive_reader = sensitive_reader
        self._secret_guard = secret_guard
        self._alta_read = alta_read
        self._occurred_time = occurred_time
        self._document_answerer = document_answerer
        self._held_title_finder = held_title_finder
        self._held_title_hint = held_title_hint
        self._uncued_documents = uncued_documents
        self._reserved_title = reserved_title
        self._text_reader = text_reader
        self._reading_keeper = reading_keeper
        self._paper_answerer = paper_answerer
        # One paper answer per event (the classic route decides twice).
        self._papers: dict[UUID, ResponsePlan | None] = {}
        self._readings: dict[UUID, ResponsePlan] = {}
        self._keeps: dict[UUID, KeepOutcome] = {}
        # One document search and one audit row per event (the classic route decides twice).
        self._documents: dict[UUID, ResponsePlan | None] = {}
        # The same cache for a question with no cue (apart: a follow-up with no slot asks both).
        self._uncued: dict[UUID, ResponsePlan | None] = {}
        # The held-title cue of an event (``None`` when it names none): titles are read once.
        self._held_cues: dict[UUID, DocumentCue | None] = {}
        # The same cache for a sensitive read: one read and one audit row per event.
        self._sensitive_reads: dict[UUID, ResponsePlan | None] = {}
        # The classic route's two calls again: one search and one audit row per event.
        self._recalls: dict[UUID, ResponsePlan | None] = {}
        # The classic route calls decide() twice on a turn that falls through (decide, then
        # handle), with the same event: keyed by event_id, an answer is attempted once per
        # event, so no audit row is written twice. The controller is built per request and
        # lives for one request, so the cache is never evicted.
        self._answers: dict[UUID, ResponsePlan | None] = {}
        self._changes: dict[UUID, ResponsePlan | None] = {}
        # The same two calls, the same event: the store is read once per event.
        self._named_requests: dict[UUID, bool] = {}

    async def handle(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan:
        """Produce one bounded response plan for a typed text event.

        Args:
            event: Validated event from the chat adapter.

        Returns:
            Deterministic, safe, or legacy response plan for the event.

        Raises:
            RuntimeError: If `decide()` returns a `SceneDescriptionRequest` —
                only a camera-capable adapter may fulfill that capability;
                `handle()` must never leak it into legacy text generation.
        """
        decision = await self.decide(event)
        if isinstance(decision, SceneDescriptionRequest):
            raise RuntimeError(
                "SceneDescriptionRequest must be fulfilled by a camera-capable "
                "adapter, not CognitiveController.handle()"
            )
        if decision is not None:
            return decision
        return await self._legacy_plan(event.payload)

    async def decide(self, event: CognitiveEvent[TextTurnPayload]) -> ControllerDecision:
        """Resolve closed policy and tool branches without generic generation.

        Args:
            event: Validated event from a text-capable channel adapter.

        Returns:
            A deterministic or policy response plan, a capability request
            that only a camera-capable adapter may fulfill, or ``None`` when
            the adapter may safely use its generic generation path.
        """
        if await self._kept_reading(event):
            return _reading_plan(READING_KEPT)
        if (paper := await self._paper_plan(event)) is not None:
            return paper
        documents = True
        need = await self._resolved_need(event)
        decision = await self._decision_for(event, need)
        if decision is None and need is InformationNeed.DOCUMENT and _is_followup(event):
            # A follow-up with no document to read (no slot, another person, an unknown speaker, a
            # deleted or unreadable source) is no cue: resolve it again as today (Plan 0093 D-27).
            documents = False
            need = await self._resolved_need(event, documents=False)
            decision = await self._decision_for(event, need)
        if decision is None and need is InformationNeed.SENSITIVE_READ:
            # The reader said the question is no sensitive one (a birthday of someone who is no
            # child of the house): resolve it again as today, so «el cumpleaños de mi tía» keeps
            # its protected path and «¿cuándo nació Mozart?» stays conversation (Plan 0079 D-5).
            need = await self._resolved_need(event, sensitive=False, documents=documents)
            decision = await self._decision_for(event, need)
        if decision is None and need is InformationNeed.GENERIC_CONVERSATION:
            return await self._uncued_plan(event)
        return decision

    async def _decision_for(
        self, event: CognitiveEvent[TextTurnPayload], need: InformationNeed
    ) -> ControllerDecision:
        """Dispatch one resolved need: the secret guard, the sensitive read or a closed branch."""
        if need is InformationNeed.SECRET_VALUE:
            return _secret_plan(event.payload.message)
        if need is InformationNeed.SENSITIVE_READ:
            return await self._sensitive_plan(event)
        if need is InformationNeed.DOCUMENT:
            return await self._document_plan(event)
        if need is InformationNeed.READ_TEXT:
            return await self._read_text_plan(event)
        return await self._closed_decision(event, need)

    async def _kept_reading(self, event: CognitiveEvent[TextTurnPayload]) -> bool:
        """Hand every turn to the reading keeper once; ``True`` when it kept the reading.

        «Sí, guárdalo» while a reading waits belongs to the reading (the robot's last offer), so a
        memory candidate offered earlier is left untouched; with no reading waiting the phrase
        keeps ADR 0021's meaning. Any other turn empties the slot (Plan 0088 D-17).
        """
        if self._reading_keeper is None:
            return False
        if event.event_id not in self._keeps:
            wants = is_keep_phrase(event.payload.message)
            self._keeps[event.event_id] = await self._reading_keeper(event, wants)
        return self._keeps[event.event_id] is KeepOutcome.KEPT

    async def _paper_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Answer a closed question about the paper just read, or ``None`` (Plan 0090).

        Only while a paper waits (the answerer says ``None`` otherwise): the answer quotes the
        paper or says a fixed phrase, never through a model, and is recorded as a marker.
        """
        if self._paper_answerer is None:
            return None
        if event.event_id not in self._papers:
            ask = classify_paper_question(event.payload.message)
            spoken = None if ask is None else await self._paper_answerer(event, ask)
            self._papers[event.event_id] = (
                None
                if spoken is None
                else ResponsePlan(
                    need=InformationNeed.PAPER_QUESTION,
                    status=KnowledgeStatus.KNOWN,
                    source=ResponseSource.DETERMINISTIC,
                    response=spoken,
                )
            )
        return self._papers[event.event_id]

    async def _read_text_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Read aloud the text in front of the camera, then offer to keep it (Plan 0088 D-17).

        Reading needs no identity. No frame and a VLM failure say their fixed phrases; a text the
        document secret detector flags is not read and nothing is offered.
        """
        if self._text_reader is None:
            return None
        if event.event_id not in self._readings:
            reply = await self._text_reader(event)
            match reply.outcome:
                case ReadingOutcome.READ if reply.text:
                    spoken = f"{reply.text} {READ_OFFER}"
                case ReadingOutcome.SECRET:
                    spoken = READ_SECRET
                case ReadingOutcome.NO_FRAME:
                    spoken = NOTHING_TO_READ
                case _:
                    spoken = COULD_NOT_READ
            self._readings[event.event_id] = _reading_plan(spoken)
        return self._readings[event.event_id]

    async def _document_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Answer a document question from the owner's documents, or fall through (``None``).

        ADR 0034 decision 3, Plan 0088 D-11 and D-15. The actor is only observed (never spends a
        grant). A found answer, or the fixed phrase of a failure, is spoken. Otherwise a strong
        cue answers «No lo encuentro en tus documentos.», or the generic denial to a stranger or
        a refused speaker; a weak cue converses, so «¿qué dice la guía de Santiago sobre el
        metro?» stays general knowledge. The answer never enters continuity.
        """
        if self._document_answerer is None:
            return None
        if event.event_id not in self._documents:
            self._documents[event.event_id] = await self._document_decision(event)
        return self._documents[event.event_id]

    async def _document_decision(
        self, event: CognitiveEvent[TextTurnPayload]
    ) -> ResponsePlan | None:
        cue = self._held_cues.get(event.event_id) or classify_document_cue(event.payload.message)
        if cue is None or self._document_answerer is None:
            return None
        actor = await self._observed_person_resolver(event)
        reply = (
            DocumentReply(text=None, denied=True)
            if actor.status is not ActivePersonStatus.IDENTIFIED
            else await self._document_answerer(actor, cue, event)
        )
        if reply.text is not None:
            return _document_answer_plan(reply.text, found=reply.found)
        # A weak cue converses only when the owner holds no such document (or was not asked): a
        # held document is never spoken for by the model (Plan 0092 Task 18, ADR 0043 dec. 5).
        if cue.strength is not CueStrength.STRONG and (reply.denied or not reply.scope_found):
            return None
        if reply.denied:
            return _unknown_plan(InformationNeed.DOCUMENT, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        return _unknown_plan(InformationNeed.DOCUMENT, NOT_IN_DOCUMENTS)

    async def _uncued_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Answer an ordinary question from a document, last of all, or converse (``None``).

        ADR 0044 decisions 1 and 2: only with the switch on, only a question, only the identified
        speaker. Nobody asked for a document, so finding none is never said. A ``sensitive`` title
        said with no cue is told by a phrase that names none (decision 3).
        """
        if not self._uncued_documents or self._document_answerer is None:
            return None
        if event.event_id not in self._uncued:
            self._uncued[event.event_id] = await self._uncued_decision(event)
        return self._uncued[event.event_id]

    async def _uncued_decision(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        cue = uncued_cue(event.payload.message)
        if cue is None or self._document_answerer is None:
            return None
        actor = await self._observed_person_resolver(event)
        if actor.status is not ActivePersonStatus.IDENTIFIED:
            return None
        if self._reserved_title is not None and await self._reserved_title(actor, event):
            return _document_answer_plan(DOCUMENT_RESERVED, found=False)
        reply = await self._document_answerer(actor, cue, event)
        return None if reply.text is None else _document_answer_plan(reply.text, found=reply.found)

    async def _closed_decision(
        self, event: CognitiveEvent[TextTurnPayload], need: InformationNeed
    ) -> ControllerDecision:
        """Run the branch of every need that existed before Plan 0079."""
        decision: ControllerDecision
        match need:
            case InformationNeed.OWN_CHILDREN_LIST | InformationNeed.OWN_CHILDREN_COUNT:
                decision = await self._own_children_plan(event, need)
            case InformationNeed.PROTECTED_HOUSEHOLD:
                decision = await self._protected_household_plan(event, need)
            case InformationNeed.AMBIGUOUS_DATE_QUERY:
                decision = _ambiguous_date_plan()
            case InformationNeed.RELATIONSHIP_OR_PROFILE:
                decision = _unknown_plan(
                    need, "No tengo relaciones familiares estructuradas verificadas."
                )
            case InformationNeed.CURRENT_DATE | InformationNeed.CURRENT_TIME:
                decision = self._clock_answer(need)
            case InformationNeed.EXPLICIT_BIRTH_DATE_AGE:
                decision = _age_plan(_age_result(event.payload.message, self._today()))
            case InformationNeed.BIOMETRIC_ENROLLMENT:
                decision = _biometric_enrollment_plan()
            case InformationNeed.ACTIVE_IDENTITY:
                decision = await self._active_identity_plan(event)
            case InformationNeed.SCENE_DESCRIPTION:
                decision = SceneDescriptionRequest()
            case (
                InformationNeed.MEMORY_ANSWER
                | InformationNeed.MEMORY_CHANGE
                | InformationNeed.PROFILE_SUMMARY
                | InformationNeed.RECALL
                | InformationNeed.RELATIVES_NAMES
            ):
                decision = await self._voice_dialogue_plan(event, need)
            case InformationNeed.UNCLEAR_SPEECH:
                # The voice routes answer it before the controller (Plan 0069 D-11); no text
                # resolves to it, but if one ever did, it is the fixed phrase, never generation.
                decision = unclear_speech_plan(expects_short_reply=False)
            case (
                InformationNeed.GENERIC_CONVERSATION
                | InformationNeed.SENSITIVE_READ
                | InformationNeed.SECRET_VALUE
                | InformationNeed.DOCUMENT
                | InformationNeed.READ_TEXT
                | InformationNeed.PAPER_QUESTION
            ):
                # The last five never get here: ``_decision_for`` routes four of them first, and
                # no rule resolves to a paper question (``decide`` asks the paper answerer first).
                decision = None
        return decision

    def _clock_answer(self, need: InformationNeed) -> ResponsePlan:
        """Answer the date or the time from the household's clock: nobody's data, no model."""
        if need is InformationNeed.CURRENT_TIME:
            return _time_plan(self._now())
        return _date_plan(self._today())

    async def _resolved_need(
        self,
        event: CognitiveEvent[TextTurnPayload],
        *,
        sensitive: bool = True,
        documents: bool = True,
    ) -> InformationNeed:
        """Resolve the closed need, then let a stored name turn a question into a protected one.

        Each resolver flag is passed only when its collaborator is wired, so the bare call of
        today stays exactly as it was. ``sensitive=False`` resolves a question as if the sensitive
        reader were not wired, and ``documents=False`` as if the document answerer were not.
        """
        message = event.payload.message
        flags: dict[str, bool] = {}
        if self._recall_answerer is not None:
            flags["recall"] = True
            if self._occurred_time:
                flags["occurred"] = True
        if sensitive and self._sensitive_reader is not None:
            flags["sensitive"] = True
            if self._alta_read:
                flags["alta"] = True
        if self._secret_guard:
            flags["secrets"] = True
        if self._memory_changer is not None:
            flags["changes"] = True
        if self._document_answerer is not None and documents:
            flags["documents"] = True
        if self._text_reader is not None:
            flags["reading"] = True
        need = self._intent_resolver(message, **flags).need
        if (
            need is InformationNeed.GENERIC_CONVERSATION
            and documents
            and await self._holds_title(event)
        ):
            return InformationNeed.DOCUMENT
        if need is InformationNeed.GENERIC_CONVERSATION and await self._asks_about_known_name(
            event
        ):
            return InformationNeed.PROTECTED_HOUSEHOLD
        return need

    async def _holds_title(self, event: CognitiveEvent[TextTurnPayload]) -> bool:
        """Tell whether a question names a title the identified speaker holds (Plan 0093 D-28).

        Only a question, only with the answerer and the finder wired, and only for the identified
        speaker: nobody else has their titles compared, so a stranger's turn is today's, byte for
        byte. The finder reads the titles at this turn's levels; one read per event.
        """
        if (
            self._held_title_finder is None
            or self._document_answerer is None
            or not asks_a_question(event.payload.message)
        ):
            return False
        if event.event_id not in self._held_cues and (
            self._held_title_hint is not None
            and not await self._held_title_hint(event.payload.message)
        ):
            self._held_cues[event.event_id] = None
        if event.event_id not in self._held_cues:
            actor = await self._observed_person_resolver(event)
            identified = actor.status is ActivePersonStatus.IDENTIFIED
            self._held_cues[event.event_id] = (
                await self._held_title_finder(actor, event) if identified else None
            )
        return self._held_cues[event.event_id] is not None

    async def _sensitive_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Answer a sensitive question through the reader, or fall through (``None``).

        ADR 0029. The actor is only observed (never spends a grant) and is handed to the reader,
        which owns the audience check, the level, the consent, the policy and the audit row. The
        reader is called once per event, since the classic route decides twice on a turn that
        falls through. A sensitive answer never enters continuity: only the legacy text turn
        writes it, and this plan never reaches it.
        """
        if self._sensitive_reader is None:
            return None
        if event.event_id not in self._sensitive_reads:
            query = classify_sensitive_question(event.payload.message, alta=self._alta_read)
            if query is None:
                self._sensitive_reads[event.event_id] = None
            else:
                actor = await self._observed_person_resolver(event)
                reply = await self._sensitive_reader(actor, query, event)
                self._sensitive_reads[event.event_id] = _sensitive_reply_plan(reply)
        return self._sensitive_reads[event.event_id]

    async def _asks_about_known_name(self, event: CognitiveEvent[TextTurnPayload]) -> bool:
        """Tell whether the owner or an adult asks for a datum of someone the household knows.

        The names are compared first: one read of the store, while judging the face and the voice
        costs seconds, and «¿sabes…?» or «¿quién es…?» are everyday questions. A visitor never
        reaches this path: their question stays conversation, where the model holds no stored
        household value, so the reply cannot tell a stored name from any other. Neither does a child or a
        guest: only the roles the policy lets read household data reach the protected path, or
        the refusal would confirm the name. It never spends a grant.
        """
        message = event.payload.message
        if self._household_names is None or not requests_data_of_a_name(message):
            return False
        if event.event_id not in self._named_requests:
            names = await self._household_names()
            self._named_requests[event.event_id] = names_someone_known(
                message, names
            ) and _may_read_the_household(await self._observed_person_resolver(event))
        return self._named_requests[event.event_id]

    async def _legacy_plan(self, payload: TextTurnPayload) -> ResponsePlan:
        """Delegate only an unclassified safe request to the existing text path."""
        result = await self._legacy_turn(payload.message, payload.conversation_id)
        return ResponsePlan(
            need=InformationNeed.GENERIC_CONVERSATION,
            status=KnowledgeStatus.UNKNOWN,
            source=ResponseSource.LEGACY_TEXT_TURN,
            response=result.response,
            emotion=result.emotion,
            duration_ms=result.duration_ms,
            # The memory offer, else the pending-topic follow-up: one phrase after the reply.
            offer=result.spoken_after,
        )

    async def _protected_household_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
        need: InformationNeed,
        actor: ActivePersonContext | None = None,
    ) -> ResponsePlan:
        """Authorize and audit a protected branch before any legacy delegation.

        When the caller did not already resolve the actor, it is only observed: this
        branch answers "not connected yet" and reads no data, so it never spends a grant.
        """
        request = AuthorizationRequest(
            actor=await self._observed_person_resolver(event) if actor is None else actor,
            action=AuthorizationAction.READ_HOUSEHOLD_DATA,
            visibility=frozenset({DataVisibility.HOUSEHOLD}),
            sensitivity=frozenset({DataSensitivity.PRIVATE}),
            consent=ConsentStatus.NOT_REQUIRED,
            correlation_id=event.correlation_id,
            requested_at=event.recorded_at,
        )
        decision = self._policy_evaluator(request)
        await self._audit_writer(request, decision)
        if decision.decision is not AuthorizationStatus.ALLOWED:
            return _unauthorized_plan(need)
        return _unknown_plan(
            need,
            "La información familiar autorizada todavía no está conectada a consultas verificadas.",
        )

    async def _active_identity_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
    ) -> ResponsePlan:
        """Confirm the speaker only from the evidence already on this request.

        Uses the observed actor and never spends a one-use grant (ADR-0015): a
        bystander asking "who am I" cannot burn the owner's read grant.
        """
        actor = await self._observed_person_resolver(event)
        if actor.status is ActivePersonStatus.IDENTIFIED and actor.display_name is not None:
            return ResponsePlan(
                need=InformationNeed.ACTIVE_IDENTITY,
                status=KnowledgeStatus.KNOWN,
                source=ResponseSource.DETERMINISTIC,
                response=f"Eres {actor.display_name}.",
            )
        return _unknown_plan(InformationNeed.ACTIVE_IDENTITY, _ACTIVE_IDENTITY_UNKNOWN_RESPONSE)

    async def _memory_answer_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
    ) -> ResponsePlan | None:
        """Answer a memory offer, or fall through to ordinary generation (``None``).

        No oracle (ADR 0021 decision 9): when an answerer is wired, the actor is resolved
        **first** for every message of this shape, whether or not an offer exists, so the
        cost never reveals whether one does; only then does the answerer read the actor's own
        candidates. The face-and-voice actor comes from the route's observing resolver, so
        no PIN grant is ever spent: a token never answers a memory offer.
        """
        answer = parse_memory_answer(event.payload.message)
        if self._memory_answerer is None or answer is None:
            return None
        if event.event_id in self._answers:
            return self._answers[event.event_id]
        actor = await self._observed_person_resolver(event)
        reply = await self._memory_answerer(answer, actor, event)
        plan = (
            None
            if reply is None
            else ResponsePlan(
                need=InformationNeed.MEMORY_ANSWER,
                status=KnowledgeStatus.KNOWN,
                source=ResponseSource.DETERMINISTIC,
                response=reply.phrase,
                expects_short_reply=reply.expects_short_reply,
            )
        )
        self._answers[event.event_id] = plan
        return plan

    async def _memory_change_plan(
        self, event: CognitiveEvent[TextTurnPayload]
    ) -> ResponsePlan | None:
        """Read a spoken change of a memory back, or fall through (``None``, Plan 0086).

        As for a memory answer, the actor is observed first for every message of this shape
        (no oracle) and never spends a grant; the changer decides who may go on. A plan
        returned here never enters continuity.
        """
        change = parse_memory_change(event.payload.message)
        if self._memory_changer is None or change is None:
            return None
        if event.event_id in self._changes:
            return self._changes[event.event_id]
        actor = await self._observed_person_resolver(event)
        reply = await self._memory_changer(change, actor, event)
        plan = (
            None
            if reply is None
            else ResponsePlan(
                need=InformationNeed.MEMORY_CHANGE,
                status=KnowledgeStatus.KNOWN,
                source=ResponseSource.DETERMINISTIC,
                response=reply.phrase,
                expects_short_reply=reply.expects_short_reply,
            )
        )
        self._changes[event.event_id] = plan
        return plan

    async def _voice_dialogue_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
        need: InformationNeed,
    ) -> ResponsePlan | None:
        """Answer one of the needs only a voice route wires, or fall through (``None``).

        Each stays inert, byte for byte, until its collaborator is injected.
        """
        if need is InformationNeed.MEMORY_ANSWER:
            return await self._memory_answer_plan(event)
        if need is InformationNeed.MEMORY_CHANGE:
            return await self._memory_change_plan(event)

        if need is InformationNeed.RECALL:
            return await self._recall_plan(event)
        if need is InformationNeed.RELATIVES_NAMES:
            return await self._relatives_plan(event)
        return await self._profile_summary_plan(event)

    async def _recall_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Answer a recall question from the owner's diary, or fall through (``None``).

        ADR 0028 decisions 4 and 5. The actor is only observed (never spends a grant). A strong
        cue answers: the worded memories, or the fixed «No me acuerdo de eso.» when nothing
        qualified or the search failed; a stranger and a refused speaker hear the profile
        refusal, so a refusal is no oracle. A weak cue answers only when something was found;
        otherwise the turn is ordinary conversation. The answer never enters continuity: a
        plan returned here is never written to it.
        """
        if self._recall_answerer is None:
            return None
        if event.event_id not in self._recalls:
            self._recalls[event.event_id] = await self._recall_decision(event)
        return self._recalls[event.event_id]

    async def _relatives_plan(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan:
        """Read the owner's relatives loaded at the alta with a fixed template (ADR 0028 d. 9).

        Resolved only with recall on. Without the household tools the question keeps today's
        protected answer. The actor is only observed (never spends a grant); a stranger and a
        refused speaker hear the profile refusal; nothing stored is «No tengo registrado eso.».
        """
        predicate = relation_of(event.payload.message)
        if self._household_tools is None or predicate is None:
            return await self._protected_household_plan(event, InformationNeed.PROTECTED_HOUSEHOLD)
        actor = await self._observed_person_resolver(event)
        if actor.status is not ActivePersonStatus.IDENTIFIED or actor.person_id is None:
            return _unknown_plan(InformationNeed.RELATIVES_NAMES, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        consent = await self._consent_resolver(event, actor)
        sided = await self._sided_relatives_plan(event, actor, consent, predicate)
        if sided is not None:
            return sided
        result = await self._household_tools.get_relatives(
            owner_entity_id=actor.person_id,
            predicate=predicate,
            actor=actor,
            consent=consent,
            correlation_id=event.correlation_id,
            requested_at=event.recorded_at,
        )
        if result.status is KnowledgeStatus.UNAUTHORIZED:
            return _unknown_plan(InformationNeed.RELATIVES_NAMES, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        if result.status is not KnowledgeStatus.KNOWN or not isinstance(result.value, tuple):
            return _unknown_plan(InformationNeed.RELATIVES_NAMES, NOT_REGISTERED)
        plan = _relatives_plan_of(relatives_sentence(predicate, result.value))
        only = (result.value[0], True) if len(result.value) == 1 else None
        return await self._with_context(event, actor, plan, only)

    async def _with_context(
        self,
        event: CognitiveEvent[TextTurnPayload],
        actor: ActivePersonContext,
        plan: ResponsePlan,
        only: tuple[str, bool] | None,
    ) -> ResponsePlan:
        """Add what the owner told about the one relative *plan* names (ADR 0044 decision 5).

        *only* is their name and whether nobody else of that kind is registered (then «mi hija»
        is them too); ``None`` when the plan names nobody or several. The fixed sentence comes
        first and unchanged, and stands alone when nothing is found.
        """
        if self._person_context is None or only is None or plan.status is not KnowledgeStatus.KNOWN:
            return plan
        if event.event_id not in self._contexts:
            name, alone = only
            relative = asked_relative(event.payload.message) if alone else None
            self._contexts[event.event_id] = await self._person_context(
                actor, name, relative, event
            )
        context = self._contexts[event.event_id]
        return _relatives_plan_of(f"{plan.response} {context}") if context else plan

    async def _sided_relatives_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
        actor: ActivePersonContext,
        consent: ConsentStatus,
        predicate: str,
    ) -> ResponsePlan | None:
        """Read the parents or one child by recorded side; ``None`` for any other relation.

        The consent is the one the children list uses (``_consent_resolver``); the actor is the
        observed one, so nothing here spends a grant.
        """
        tools = self._household_tools
        if tools is None or actor.person_id is None:
            return None
        if predicate in _PARENT_SIDES:
            parents = await tools.get_parents(
                owner_entity_id=actor.person_id,
                actor=actor,
                consent=consent,
                correlation_id=event.correlation_id,
                requested_at=event.recorded_at,
            )
            side = _PARENT_SIDES[predicate]
            plan = _sided_plan(SideGroup.PARENTS, parents, side)
            return await self._with_context(event, actor, plan, _the_only_one(parents, side))
        if predicate in _CHILD_SIDES:
            children = await tools.get_children_by_side(
                parent_entity_id=actor.person_id,
                actor=actor,
                consent=consent,
                correlation_id=event.correlation_id,
                requested_at=event.recorded_at,
            )
            asked = _CHILD_SIDES[predicate]
            plan = _sided_plan(SideGroup.CHILDREN, children, asked)
            return await self._with_context(event, actor, plan, _the_only_one(children, asked))
        return None

    async def _recall_decision(self, event: CognitiveEvent[TextTurnPayload]) -> ResponsePlan | None:
        """Decide the recall plan of one event (cached by ``_recall_plan``)."""
        cue = classify_recall_cue(
            event.payload.message, today=self._today(), occurred=self._occurred_time
        )
        if cue is None or self._recall_answerer is None:
            return None
        strong = cue.strength is CueStrength.STRONG
        actor = await self._observed_person_resolver(event)
        reply = (
            RecallReply(text=None, denied=True)
            if actor.status is not ActivePersonStatus.IDENTIFIED
            else await self._recall_answerer(actor, cue, event)
        )
        if reply.found and reply.text is not None:
            return ResponsePlan(
                need=InformationNeed.RECALL,
                status=KnowledgeStatus.KNOWN,
                source=ResponseSource.DETERMINISTIC,
                response=reply.text,
            )
        if not strong:
            return None
        if reply.denied:
            return _unknown_plan(InformationNeed.RECALL, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        return _unknown_plan(InformationNeed.RECALL, NO_MEMORY)

    async def _profile_summary_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
    ) -> ResponsePlan | None:
        """Read back the speaker's own profile card, or fall through (``None``) without a seam.

        The actor is only observed (never spends a grant). A stranger and an identified person
        the policy refused hear the same phrase, so a refusal is no oracle (ADR 0026 decision 5);
        a failed audit or read is told apart because it is not a refusal.
        """
        if self._profile_summarizer is None:
            return None
        actor = await self._observed_person_resolver(event)
        if actor.status is not ActivePersonStatus.IDENTIFIED:
            return _unknown_plan(InformationNeed.PROFILE_SUMMARY, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        reply = await self._profile_summarizer(actor, event)
        if reply.denied:
            return _unknown_plan(InformationNeed.PROFILE_SUMMARY, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
        if reply.text is None:
            return _unknown_plan(
                InformationNeed.PROFILE_SUMMARY, _PROFILE_SUMMARY_UNAVAILABLE_RESPONSE
            )
        return ResponsePlan(
            need=InformationNeed.PROFILE_SUMMARY,
            status=KnowledgeStatus.KNOWN,
            source=ResponseSource.DETERMINISTIC,
            response=reply.text,
        )

    async def _own_children_plan(
        self,
        event: CognitiveEvent[TextTurnPayload],
        need: InformationNeed,
    ) -> ResponsePlan:
        """Dispatch only self-child patterns through the closed family-tool seam."""
        actor = await self._active_person_resolver(event)
        if self._household_tools is None or actor.person_id is None:
            return await self._protected_household_plan(event, need, actor)
        consent = await self._consent_resolver(event, actor)
        result = (
            await self._household_tools.get_children(
                parent_entity_id=actor.person_id,
                actor=actor,
                consent=consent,
                correlation_id=event.correlation_id,
                requested_at=event.recorded_at,
            )
            if need is InformationNeed.OWN_CHILDREN_LIST
            else await self._household_tools.count_children(
                parent_entity_id=actor.person_id,
                actor=actor,
                consent=consent,
                correlation_id=event.correlation_id,
                requested_at=event.recorded_at,
            )
        )
        return _household_tool_plan(need, result)


def _age_result(message: str, today: date) -> ToolResult:
    """Calculate age only when the request supplies one strict ISO date."""
    match = _ISO_DATE_PATTERN.search(message)
    if match is None:
        return ToolResult(
            tool_name="calculate_age",
            status=KnowledgeStatus.UNKNOWN,
            reason="a strict ISO birth date is required",
        )
    return calculate_age(match.group(), today)


def _date_plan(today: date) -> ResponsePlan:
    """Build the deterministic current-date response plan."""
    words = spoken_date(today)
    return _clock_plan(
        InformationNeed.CURRENT_DATE,
        get_current_date(today),
        response=f"Hoy es {words}.",
        claim=f"La fecha actual es {words}.",
    )


def _time_plan(now: datetime) -> ResponsePlan:
    """Build the deterministic current-time response plan."""
    words = spoken_time(now)
    return _clock_plan(
        InformationNeed.CURRENT_TIME, get_current_time(now), response=words, claim=words
    )


def _clock_plan(
    need: InformationNeed, result: ToolResult, *, response: str, claim: str
) -> ResponsePlan:
    """Wrap a clock reading: words for the voice, the ISO value in the tool result."""
    return ResponsePlan(
        need=need,
        status=result.status,
        source=ResponseSource.DETERMINISTIC,
        response=response,
        tool_results=(result,),
        claims=(
            ResponseClaim(text=claim, status=KnowledgeStatus.KNOWN, tool_name=result.tool_name),
        ),
    )


def _ambiguous_date_plan() -> ResponsePlan:
    """Ask for a safe clarification when a known STT date form is ambiguous."""
    return _unknown_plan(
        InformationNeed.AMBIGUOUS_DATE_QUERY,
        "No entendí si preguntas por la fecha actual o por información personal. "
        "¿Podrías reformularlo?",
    )


def _age_plan(result: ToolResult) -> ResponsePlan:
    """Build an evidence-backed age answer or an explicit unknown response."""
    if result.status is KnowledgeStatus.UNKNOWN:
        return _unknown_plan(
            InformationNeed.EXPLICIT_BIRTH_DATE_AGE,
            "No puedo calcular la edad sin una fecha de nacimiento ISO válida.",
            result,
        )
    return ResponsePlan(
        need=InformationNeed.EXPLICIT_BIRTH_DATE_AGE,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=f"La edad calculada es {result.value} años.",
        tool_results=(result,),
        claims=(
            ResponseClaim(
                text=f"La edad calculada es {result.value} años.",
                status=KnowledgeStatus.KNOWN,
                tool_name=result.tool_name,
            ),
        ),
    )


def _reading_plan(spoken: str) -> ResponsePlan:
    """A reading's plan: recorded with its marker, never the text read (Plan 0088 D-18)."""
    return ResponsePlan(
        need=InformationNeed.READ_TEXT,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=spoken,
    )


def _document_answer_plan(text: str, *, found: bool) -> ResponsePlan:
    """The spoken answer of the document answerer (never through a model, never in continuity)."""
    return ResponsePlan(
        need=InformationNeed.DOCUMENT,
        status=KnowledgeStatus.KNOWN if found else KnowledgeStatus.UNKNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=text,
    )


def _is_followup(event: CognitiveEvent[TextTurnPayload]) -> bool:
    """Whether the message is one of the follow-up forms that name no document (D-27)."""
    cue = classify_document_cue(event.payload.message)
    return cue is not None and cue.followup


def _unknown_plan(
    need: InformationNeed,
    response: str,
    result: ToolResult | None = None,
) -> ResponsePlan:
    """Build an explicit unknown outcome without calling legacy generation."""
    return ResponsePlan(
        need=need,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=response,
        tool_results=() if result is None else (result,),
    )


#: The fixed phrase of every sensitive outcome that carries no text of its own.
_SENSITIVE_PHRASES: dict[SensitiveOutcome, str] = {
    SensitiveOutcome.NOT_ALONE: NOT_ALONE,
    SensitiveOutcome.RETRY_VOICE: SECURITY_VOICE_RETRY,
    SensitiveOutcome.DENIED: _PROFILE_SUMMARY_UNKNOWN_RESPONSE,
    SensitiveOutcome.UNAVAILABLE: _PROFILE_SUMMARY_UNAVAILABLE_RESPONSE,
}


def _sensitive_reply_plan(reply: SensitiveReply) -> ResponsePlan | None:
    """Map the reader's outcome to a plan; ``None`` is ordinary conversation (not a house topic)."""
    need = InformationNeed.SENSITIVE_READ
    match reply.outcome:
        case SensitiveOutcome.NOT_HOUSEHOLD:
            return None
        case SensitiveOutcome.ANSWERED if reply.text is not None:
            return ResponsePlan(
                need=need,
                status=KnowledgeStatus.KNOWN,
                source=ResponseSource.DETERMINISTIC,
                response=reply.text,
            )
        case SensitiveOutcome.NOT_REGISTERED:
            return _unknown_plan(need, NOT_REGISTERED if reply.text is None else reply.text)
        case _:
            # An answer without a text is a reader bug: say it could not be read, never guess.
            return _unknown_plan(
                need, _SENSITIVE_PHRASES.get(reply.outcome, _PROFILE_SUMMARY_UNAVAILABLE_RESPONSE)
            )


def _secret_plan(message: str) -> ResponsePlan:
    """Refuse a stated or asked secret value: no model, no actor, nothing stored (ADR 0029).

    One log line per secret turn with its kind, never a text.
    """
    kind = secret_kind(message)
    if kind is not None:
        logger.info(
            "Secret turn: %s", kind.value, extra={"event": "secret.turn", "kind": kind.value}
        )
    return _unknown_plan(InformationNeed.SECRET_VALUE, SECRET_REFUSAL)


def _biometric_enrollment_plan() -> ResponsePlan:
    """Reject face enrollment without ever touching a camera or a model."""
    return ResponsePlan(
        need=InformationNeed.BIOMETRIC_ENROLLMENT,
        status=KnowledgeStatus.UNKNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=_BIOMETRIC_ENROLLMENT_RESPONSE,
    )


def _unauthorized_plan(need: InformationNeed) -> ResponsePlan:
    """Build a non-disclosing protected-household response."""
    return ResponsePlan(
        need=need,
        status=KnowledgeStatus.UNAUTHORIZED,
        source=ResponseSource.DETERMINISTIC,
        response="No puedo acceder a información familiar privada sin una autorización comprobada.",
    )


def _household_tool_plan(
    need: InformationNeed,
    result: HouseholdToolResult,
) -> ResponsePlan:
    """Translate a closed tool result into deterministic Spanish without an LLM."""
    tool_result = ToolResult(
        tool_name=result.tool_name.value,
        status=result.status,
        value=_response_tool_value(result.value),
        reason=result.reason,
    )
    if result.status is KnowledgeStatus.UNAUTHORIZED:
        return _unauthorized_plan(need)
    if result.status is KnowledgeStatus.CONTRADICTORY:
        return ResponsePlan(
            need=need,
            status=KnowledgeStatus.CONTRADICTORY,
            source=ResponseSource.DETERMINISTIC,
            response="Tengo datos familiares en conflicto y necesito una confirmación autorizada.",
            tool_results=(tool_result,),
        )
    if result.status is not KnowledgeStatus.KNOWN:
        return _unknown_plan(
            need,
            "No tengo información familiar verificada para responder esa pregunta.",
            tool_result,
        )
    if need is InformationNeed.OWN_CHILDREN_LIST and isinstance(result.value, tuple):
        names = spanish_join(result.value)
        response = CHILDREN_LIST_SENTENCE.format(names)
    elif need is InformationNeed.OWN_CHILDREN_COUNT and isinstance(result.value, int):
        response = f"Tienes {result.value} hijos."
    else:
        return _unknown_plan(
            need,
            "No tengo información familiar verificada para responder esa pregunta.",
            tool_result,
        )
    return ResponsePlan(
        need=need,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=response,
        tool_results=(tool_result,),
        claims=(
            ResponseClaim(
                text=response, status=KnowledgeStatus.KNOWN, tool_name=tool_result.tool_name
            ),
        ),
    )


def _response_tool_value(value: str | int | tuple[str, ...] | None) -> str | int | None:
    """Adapt a closed family-tool value to the narrower P0.3 response contract."""
    return ", ".join(value) if isinstance(value, tuple) else value


# The relations whose side is recorded, and the side each question asks for (Plan 0080 D-4):
# ``None`` is the plural question, which asks for every member of the group.
_PARENT_SIDES: dict[str, Side | None] = {
    "has_mother": Side.FEMALE,
    "has_father": Side.MALE,
    "has_parent": None,
}
# One child asked for by side: the marker the question stands for (Plan 0080 D-4).
_CHILD_SIDES: dict[str, Side] = {"daughter_of": Side.FEMALE, "son_of": Side.MALE}


def _relatives_plan_of(sentence: str) -> ResponsePlan:
    """The deterministic plan of a relatives sentence; it never enters continuity."""
    return ResponsePlan(
        need=InformationNeed.RELATIVES_NAMES,
        status=KnowledgeStatus.KNOWN,
        source=ResponseSource.DETERMINISTIC,
        response=sentence,
    )


def _the_only_one(names: SidedNames, asked: Side | None) -> tuple[str, bool] | None:
    """The one name the sided sentence says, and whether nobody else can be of the asked side.

    ``None`` when it says several. A relative with no recorded side may be of the asked one, so
    with one of them registered the name alone tells who a memory is about.
    """
    recorded = {Side.FEMALE: names.female, Side.MALE: names.male, None: ()}[asked]
    said = recorded or (*names.female, *names.male, *names.unlabelled)
    return (said[0], bool(recorded) and not names.unlabelled) if len(said) == 1 else None


def _sided_plan(group: SideGroup, names: SidedNames, asked: Side | None) -> ResponsePlan:
    """Word a group read by side: the refusal, «No tengo registrado eso.» or the sentence."""
    if names.status is KnowledgeStatus.UNAUTHORIZED:
        return _unknown_plan(InformationNeed.RELATIVES_NAMES, _PROFILE_SUMMARY_UNKNOWN_RESPONSE)
    sentence = (
        sided_sentence(group, asked, names) if names.status is KnowledgeStatus.KNOWN else None
    )
    if sentence is None:
        return _unknown_plan(InformationNeed.RELATIVES_NAMES, NOT_REGISTERED)
    return _relatives_plan_of(sentence)
