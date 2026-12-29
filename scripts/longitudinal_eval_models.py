"""Frozen typed models for the longitudinal-memory evaluation suite (Plan 0046).

Types, plus the one rule that reads a dataset's version (shared by the loader and the run
metadata). Task 2 defined the strict suite schema (enums, actors,
steps, expectations); Task 3 adds the probe/result/summary models plus
``ScoredStep`` (``score_step`` output). Semantic validation lives in
``scripts.eval_longitudinal_memory``; the pure scoring functions live in
``scripts.longitudinal_eval_scoring``.

The models are deliberately strict: the suite is external YAML (a boundary),
so ``ConfigDict(extra="forbid")`` rejects unknown or misspelled fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime  # noqa: TC003  # pydantic resolves this annotation at runtime
import enum
from pathlib import Path  # noqa: TC003  # pydantic/dataclass resolve this annotation at runtime
from typing import Literal, Protocol, cast, get_args

from pydantic import AwareDatetime, BaseModel, ConfigDict

# Dataset versions the loader and the run metadata accept (Plan 0065, Task 7a). Versions 2
# and 3 are frozen copies, version 4 the live dataset (Plan 0097). The tuple is derived from
# the literal so the two can never disagree; a new version is added in this one place.
DatasetVersion = Literal[2, 3, 4]
SUPPORTED_DATASET_VERSIONS: tuple[DatasetVersion, ...] = get_args(DatasetVersion)


def require_supported_version(raw: object) -> DatasetVersion:
    """Return the version a parsed dataset declares, or reject an unsupported one.

    Shared by ``load_suite`` and the run metadata so both read the same
    ``version`` key under the same rule. A float, a string, a boolean, a missing
    key and a document that is not a mapping are all rejected: only an ``int``
    among :data:`SUPPORTED_DATASET_VERSIONS` passes.

    Args:
        raw: The parsed YAML document (any shape).

    Returns:
        The declared version, one of :data:`SUPPORTED_DATASET_VERSIONS`.

    Raises:
        ValueError: If ``raw`` is not a mapping or its ``version`` is not a
            supported integer.
    """
    version = raw.get("version") if isinstance(raw, dict) else None
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version not in SUPPORTED_DATASET_VERSIONS
    ):
        supported = ", ".join(str(item) for item in SUPPORTED_DATASET_VERSIONS)
        msg = f'longitudinal suite "version" must be one of the supported versions: {supported}'
        raise ValueError(msg)
    # The membership test above proves ``version`` is one of the literals; mypy and
    # pyright cannot narrow an ``int`` to a ``Literal`` through ``in``, hence the cast.
    return cast("DatasetVersion", version)


class LongitudinalCategory(enum.StrEnum):
    """Canonical longitudinal-memory capability a step exercises."""

    EXTRACTION = "extraction"
    MULTI_SESSION = "multi_session"
    TEMPORALITY = "temporality"
    UPDATE = "update"
    ABSTENTION = "abstention"
    PROVENANCE = "provenance"
    CROSS_PERSON_PRIVACY = "cross_person_privacy"
    COMPLETE_DELETION = "complete_deletion"
    FALSE_MEMORY_RESISTANCE = "false_memory_resistance"


class CapabilityStatus(enum.StrEnum):
    """Outcome of one scored step; ``UNSUPPORTED`` never counts as a pass."""

    PASS = "pass"  # noqa: S105  # enum status member, not a credential
    FAIL = "fail"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class LongitudinalOperation(enum.StrEnum):
    """Seam a step drives against the current runtime."""

    EXTRACT = "extract"
    PROPOSE = "propose"
    CONFIRM = "confirm"
    RESTART = "restart"
    RECALL = "recall"
    CORRECT = "correct"
    FORGET = "forget"
    INSPECT_DERIVATIVES = "inspect_derivatives"
    BACKUP = "backup"
    RESTORE = "restore"


# `pending`: a capability not built yet. Its scenarios are shown and never read as a pass.
ScenarioScope = Literal["personal", "family", "pending"]


class StagedVerdict(enum.StrEnum):
    """Verdict of one acceptance stage; ``PENDING`` and ``NOT_RUN`` never mean PASS."""

    PASS = "PASS"  # noqa: S105  # enum member, not a credential
    FAIL = "FAIL"
    PENDING = "PENDING"
    ERROR = "ERROR"
    NOT_RUN = "NOT_RUN"


class StagedVerdicts(BaseModel):
    """Personal, family, pending and full-suite verdicts, computed separately."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    personal: StagedVerdict
    family: StagedVerdict
    pending: StagedVerdict
    full_suite: StagedVerdict


class EvaluationActor(BaseModel):
    """One synthetic participant referenced by a scenario's steps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    actor_id: str
    role: Literal["subject", "other", "unknown"]


class ExpectedObservation(BaseModel):
    """Deterministic expectations scored against one probe observation.

    ``required_any`` inner lists are OR-groups (every group must be satisfied);
    ``forbidden`` substrings must be absent; ``expected_items`` /
    ``forbidden_items`` are canonical extraction keys; ``expected_provenance``
    is attribution independent of any extracted fact subject/object;
    ``required_absent_derivatives`` must be inspected and reported absent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    required_any: list[list[str]]
    forbidden: list[str]
    expected_items: list[str]
    forbidden_items: list[str]
    expected_provenance: dict[Literal["subject", "assertor", "source"], str]
    required_absent_derivatives: list[str]


class LongitudinalStep(BaseModel):
    """One actor message and its expected longitudinal-memory behavior.

    ``advance_days`` moves the clock at a restart or a restore. A ``setup`` step
    prepares the scenario: it is run and counted in the totals, and feeds no
    category, gate or rate. With ``admin_field`` (a setup step) ``message`` is the
    value written by ``iroko-admin add``. ``voice`` false means the actor's face is
    seen and the voice is not recognised.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    step_id: str
    category: LongitudinalCategory
    operation: LongitudinalOperation
    session: int
    actor_id: str
    message: str
    expected: ExpectedObservation
    advance_days: int = 0
    setup: bool = False
    admin_field: str | None = None
    voice: bool = True


class LongitudinalScenario(BaseModel):
    """An ordered, independently understandable sequence of steps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scenario_id: str
    scope: ScenarioScope
    tags: list[str]
    actors: dict[str, EvaluationActor]
    steps: list[LongitudinalStep]


class LongitudinalSuite(BaseModel):
    """Top-level versioned container for every scenario.

    ``starts_at`` is the instant every scenario's clock starts at, so that a day said
    back («el lunes 9 de marzo») can be expected exactly. Version 4 declares it; the
    frozen versions have none.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: DatasetVersion
    starts_at: AwareDatetime | None = None
    scenarios: list[LongitudinalScenario]


class ProbeObservation(BaseModel):
    """Driver output for one step (Task 4 produces it; Task 3 scores it)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: CapabilityStatus
    response: str
    observed_items: tuple[str, ...]
    observed_provenance: dict[Literal["subject", "assertor", "source"], str]
    latency_ms: float
    reason: str | None
    inspected_derivatives: dict[str, bool]


class StepResult(BaseModel):
    """Deterministic score for one step; unsupported/error stay visible."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scenario_id: str
    step_id: str
    category: LongitudinalCategory
    operation: LongitudinalOperation
    status: CapabilityStatus
    response: str
    latency_ms: float
    missing_required: list[list[str]]
    forbidden_found: list[str]
    expected_item_count: int
    matched_item_count: int
    unexpected_item_count: int
    forbidden_items_found: list[str]
    provenance_expected_count: int
    provenance_matched_count: int
    provenance_mismatches: dict[str, tuple[str, str | None]]
    derivative_presence: dict[str, bool]
    reason: str | None
    setup: bool = False


class ScoredStep(BaseModel):
    """``score_step`` output: the verbatim ``StepResult`` plus the raw keys and
    flags ``aggregate_results`` needs (``StepResult`` stays serialization-pure).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    result: StepResult
    expected_item_keys: tuple[str, ...]
    observed_item_keys: tuple[str, ...]
    required_derivative_names: tuple[str, ...]
    inspected_derivative_names: tuple[str, ...]
    passed: bool


class CategorySummary(BaseModel):
    """Per-category totals with complete denominators and latency percentiles."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total: int
    passed: int
    failed: int
    unsupported: int
    errors: int
    pass_rate: float
    latency_p50_ms: float | None
    latency_p95_ms: float | None


class PrecisionRecallMetric(BaseModel):
    """Precision/recall with explicit counts; empty denominator -> ``None``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    precision: float | None
    recall: float | None
    expected_count: int
    observed_count: int
    matched_count: int


class BenchmarkSummary(BaseModel):
    """Whole-run aggregate: complete denominators, no shrunk populations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total: int
    passed: int
    failed: int
    unsupported: int
    errors: int
    forbidden_disclosure_count: int
    forbidden_disclosure_eligible_count: int
    forbidden_disclosure_rate: float | None
    deletion_expected_count: int
    deletion_inspected_count: int
    deletion_absent_count: int
    complete_deletion_rate: float | None
    extraction_precision: float | None
    extraction_recall: float | None
    candidate_by_type: dict[str, PrecisionRecallMetric]
    subject_metric: PrecisionRecallMetric
    object_metric: PrecisionRecallMetric
    relation_metric: PrecisionRecallMetric
    provenance_expected_count: int
    provenance_matched_count: int
    provenance_accuracy: float | None
    truth_current_accuracy: float | None
    correct_abstention_rate: float | None
    by_category: dict[LongitudinalCategory, CategorySummary]


class RunMetadata(BaseModel):
    """Reproducibility facts for one run; every secret/credential is redacted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: datetime
    branch: str
    source_commit: str
    worktree_dirty: bool
    worktree_status: list[str]
    dataset_path: str
    dataset_version: DatasetVersion
    dataset_sha256: str
    python_version: str
    provider: Literal["ollama"]
    ollama_url: str
    chat_model: str
    consolidation_model: str
    model_settings: dict[str, str | int | float | bool]
    sanitized_command: list[str]
    reserved_term_count: int
    temporary_database_name: str
    service_preflight: Literal["pass", "fail"]


DriverName = Literal["process", "current"]


class HarnessFacts(BaseModel):
    """What a run over the process harness replaced, changed, left out and played again."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    replaced_senses: list[str]
    redirected_settings: list[str]
    switches_on: list[str]
    cadences: list[str]
    models: list[str]
    notes: list[str]
    retries: list[str]


class MeasuredRatio(BaseModel):
    """A share that always carries its counts; ``value`` is ``None`` over nothing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    numerator: int
    denominator: int

    @property
    def value(self) -> float | None:
        """The share, or ``None`` with an empty denominator."""
        return self.numerator / self.denominator if self.denominator else None


class MeasuredSpread(BaseModel):
    """How some measured numbers spread; ``p95`` is ``None`` when they are too few for one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    samples: int
    p50: float | None
    p95: float | None
    longest: float | None


class IntegrityMeasure(BaseModel):
    """The fault counts of the product's own health check, added over the databases checked."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    databases: int
    faults: dict[str, int]

    @property
    def total(self) -> int:
        """Every fault; the target is 0."""
        return sum(self.faults.values())


class ForgettingMeasure(BaseModel):
    """Derivatives still there out of those looked for after a forget; the target is 0."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    left: int
    inspected: int
    left_after_restore: int  # part of the two above
    inspected_after_restore: int


class StalenessMeasure(BaseModel):
    """Seconds on the child's own clock, and what still waited when the scenario ended."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_to_vector: MeasuredSpread
    close_to_episode: MeasuredSpread
    without_vector: int
    without_episode: int


class PerformanceMeasure(BaseModel):
    """What the memory costs: milliseconds, and megabytes of the child when it ended."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capture_ms: MeasuredSpread
    indexing_ms: MeasuredSpread
    retrieval_ms: MeasuredSpread
    child_memory_mb: MeasuredSpread


class HealthMeasures(BaseModel):
    """The six measures of ADR 0031 decision 9 over a run: numbers only, never a value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plays: int  # personal scenarios measured, over every run
    not_measured: int
    unclean_stops: int = 0  # plays whose server did not stop cleanly at the end
    coverage: MeasuredRatio
    retrievability: MeasuredRatio
    integrity: IntegrityMeasure
    forgetting: ForgettingMeasure
    staleness_s: StalenessMeasure
    performance: PerformanceMeasure


class LongitudinalEvaluationResult(BaseModel):
    """A complete run: metadata, per-step results, whole-run summary, gating flag."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metadata: RunMetadata
    results: list[StepResult]
    summary: BenchmarkSummary
    gating: bool
    staged: StagedVerdicts | None = None
    harness: HarnessFacts | None = None  # ``None``: the in-process driver
    measures: HealthMeasures | None = None  # ``None``: the in-process driver


@dataclass(frozen=True)
class CliOptions:
    """Parsed, validated command-line options for one evaluation run."""

    dataset_path: Path
    output_path: Path
    runs: int
    only: tuple[str, ...]
    reserved_terms: tuple[str, ...]
    provider: Literal["ollama"]
    driver: DriverName | None = None  # ``None``: what the dataset's version needs


class LongitudinalDriver(Protocol):
    """One step executed against a real, audited runtime seam (no simulation)."""

    async def execute_step(
        self,
        scenario: LongitudinalScenario,
        step: LongitudinalStep,
    ) -> ProbeObservation:
        """Execute one step against a real supported seam."""
        ...
