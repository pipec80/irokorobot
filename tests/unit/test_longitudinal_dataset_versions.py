"""The dataset versions: the live version 4 and the frozen copies of 2 and 3.

Version 3 (Plan 0065) is version 2 plus two personal scenarios, with
``provenance_attribution`` moved to the family stage. Version 4 (Plan 0097) adds
the ``pending`` scope and the scenarios the process harness can play. The tests
pin both deltas, the comparability cuts the headers declare and the product
phrases version 4 expects. Nothing here reaches Ollama, the network or a
database.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import hashlib
import inspect
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from server.backup import restore_command
from server.cognition.recall_cues import WhenKind
from server.cognition.response_plan import NO_MEMORY, NOT_REGISTERED, SECURITY_VOICE_RETRY
from server.cognition.spoken_dates import DayWindow
from server.memory.lexicon import (
    ANSWER_SAVED_PHRASE,
    CHANGE_CORRECT_QUESTION,
    CHANGE_CORRECTED,
    OFFER_QUESTION,
)
from server.memory.recall_answer import word_when
from server.memory.recall_search import RecallHit
from server.memory.recall_store import RecallUnit
from server.settings import Settings, settings
import yaml

from scripts import longitudinal_eval_metadata as metadata_mod, longitudinal_eval_models as models
from scripts.eval_longitudinal_memory import load_suite
from scripts.longitudinal_eval_metadata import collect_run_metadata
from scripts.longitudinal_eval_scoring import score_step
from server import admin_cli

_EVALS = Path(__file__).resolve().parents[1] / "evals"
_LIVE = _EVALS / "golden_longitudinal_memory.yaml"
_FROZEN_V2 = _EVALS / "golden_longitudinal_memory_v2.yaml"
_FROZEN_V3 = _EVALS / "golden_longitudinal_memory_v3.yaml"

# The frozen copy is the byte-for-byte version-2 file of Plan 0056 (LF endings are
# enforced by .gitattributes, so the digest is the same on every platform). Editing
# it breaks this pin on purpose: a frozen baseline is replaced, never patched.
_FROZEN_V2_SHA256 = "3ba532c3521db99c509a704be64c84e923748594cf442776d0d77a5fd77c4913"
_FROZEN_V3_SHA256 = "22612ebc76d4ac0ebeb9f539eccc5198ce06e718b2e6a3fd7f2bd84dcc356e2b"


def _fake_git(*args: str) -> str:
    """Stand in for ``git`` so metadata collection never shells out."""
    if args[:2] == ("rev-parse", "--abbrev-ref"):
        return "feat/0065-cm3b-a-writer-core"
    if args[:1] == ("rev-parse",):
        return "0" * 40
    return ""


@pytest.fixture(autouse=True)
def _stable_metadata_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep ``collect_run_metadata`` away from git and the configured database."""
    monkeypatch.setattr(metadata_mod, "_git", _fake_git)
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "brain.db")


@pytest.mark.unit
def test_the_supported_dataset_versions_are_two_three_and_four() -> None:
    assert models.SUPPORTED_DATASET_VERSIONS == (2, 3, 4)


@pytest.mark.unit
def test_the_live_dataset_declares_version_four() -> None:
    assert load_suite(_LIVE).version == 4


@pytest.mark.unit
def test_the_frozen_v3_copy_keeps_its_eleven_scenarios_and_thirty_steps() -> None:
    suite = load_suite(_FROZEN_V3)

    assert suite.version == 3
    assert len(suite.scenarios) == 11
    assert sum(len(scenario.steps) for scenario in suite.scenarios) == 30


@pytest.mark.unit
def test_the_frozen_v3_copy_is_byte_for_byte_the_plan_0065_dataset() -> None:
    assert hashlib.sha256(_FROZEN_V3.read_bytes()).hexdigest() == _FROZEN_V3_SHA256


@pytest.mark.unit
def test_the_frozen_v2_copy_loads_through_the_same_loader_as_version_two() -> None:
    assert load_suite(_FROZEN_V2).version == 2


@pytest.mark.unit
def test_the_frozen_v2_copy_is_byte_for_byte_the_plan_0056_dataset() -> None:
    assert hashlib.sha256(_FROZEN_V2.read_bytes()).hexdigest() == _FROZEN_V2_SHA256


# The two scenarios version 3 adds to the version-2 set (Plan 0065, Task 7b).
_NEW_IN_V3 = ("personal_provenance_owner_statement", "personal_access_code_pending")
# What the live dataset's header declares about the cut with the version-2 baseline,
# per dataset: (whole suite, personal stage, family stage), each as scenarios / steps.
_HEADER_SIZES = {
    _FROZEN_V2: ("9 scenarios / 25 steps", "7 scenarios / 18 steps", "2 scenarios / 7 steps"),
    _FROZEN_V3: ("11 scenarios / 30 steps", "8 scenarios / 21 steps", "3 scenarios / 9 steps"),
}
# Unsupported steps per dataset: every step but the single extraction one.
_HEADER_UNSUPPORTED = {_FROZEN_V2: 24, _FROZEN_V3: 29}


def _by_id(path: Path) -> dict[str, models.LongitudinalScenario]:
    """One dataset's scenarios keyed by id, in file order."""
    return {scenario.scenario_id: scenario for scenario in load_suite(path).scenarios}


def _header(path: Path) -> str:
    """The comment block a dataset opens with."""
    return path.read_text(encoding="utf-8").split("\nversion:", maxsplit=1)[0]


def _size(scenarios: list[models.LongitudinalScenario]) -> str:
    """``N scenarios / M steps``, the wording the dataset header uses."""
    return f"{len(scenarios)} scenarios / {sum(len(s.steps) for s in scenarios)} steps"


@pytest.mark.unit
def test_version_three_is_version_two_plus_exactly_the_two_new_scenarios() -> None:
    frozen = _by_id(_FROZEN_V2)
    live = _by_id(_FROZEN_V3)

    assert set(live) - set(frozen) == set(_NEW_IN_V3)
    assert set(frozen) <= set(live)
    assert len(live) == len(frozen) + len(_NEW_IN_V3)
    # The shared scenarios keep their relative order.
    assert [sid for sid in live if sid not in _NEW_IN_V3] == list(frozen)


@pytest.mark.unit
def test_the_only_change_to_a_version_two_scenario_is_the_scope_of_provenance_attribution() -> None:
    """ADR 0022 decision 5: a fact reported by another person leaves the personal stage."""
    frozen = _by_id(_FROZEN_V2)
    live = _by_id(_FROZEN_V3)

    changed = [
        scenario_id for scenario_id, scenario in frozen.items() if live[scenario_id] != scenario
    ]

    assert changed == ["provenance_attribution"]
    before = frozen["provenance_attribution"]
    assert (before.scope, live["provenance_attribution"].scope) == ("personal", "family")
    assert live["provenance_attribution"] == before.model_copy(update={"scope": "family"})


@pytest.mark.unit
def test_the_new_scenarios_are_personal_and_the_family_stage_only_gains_the_moved_one() -> None:
    frozen = _by_id(_FROZEN_V2)
    live = _by_id(_FROZEN_V3)

    assert {live[scenario_id].scope for scenario_id in _NEW_IN_V3} == {"personal"}
    family = {sid for sid, scenario in live.items() if scenario.scope == "family"}
    frozen_family = {sid for sid, scenario in frozen.items() if scenario.scope == "family"}
    assert family == {*frozen_family, "provenance_attribution"}


@pytest.mark.unit
@pytest.mark.parametrize("dataset", [_FROZEN_V2, _FROZEN_V3], ids=["frozen-v2", "frozen-v3"])
def test_the_header_declares_the_comparability_cut_with_the_sizes_the_files_really_have(
    dataset: Path,
) -> None:
    """The cut is written where the dataset is read; its numbers are the real ones."""
    scenarios = list(_by_id(dataset).values())
    personal = [s for s in scenarios if s.scope == "personal"]
    family = [s for s in scenarios if s.scope == "family"]
    header = _header(_FROZEN_V3)

    assert "COMPARABILITY CUT" in header
    declared = _HEADER_SIZES[dataset]
    assert (_size(scenarios), _size(personal), _size(family)) == declared
    for size in declared:
        assert size in header
    steps = [step for scenario in scenarios for step in scenario.steps]
    unsupported = [s for s in steps if s.operation is not models.LongitudinalOperation.EXTRACT]
    assert len(unsupported) == _HEADER_UNSUPPORTED[dataset]
    assert f"{_HEADER_UNSUPPORTED[dataset]} unsupported steps" in header


@pytest.mark.unit
@pytest.mark.parametrize(
    "dataset, expected",
    [
        pytest.param(_FROZEN_V2, 2, id="frozen-v2"),
        pytest.param(_FROZEN_V3, 3, id="frozen-v3"),
        pytest.param(_LIVE, 4, id="live-v4"),
    ],
)
def test_the_run_metadata_reports_the_version_the_dataset_declares(
    dataset: Path, expected: int
) -> None:
    assert collect_run_metadata(dataset, [], []).dataset_version == expected


@pytest.mark.unit
@pytest.mark.parametrize("text", ["version: 5\nscenarios: []\n", "scenarios: []\n", "- a\n- b\n"])
def test_the_run_metadata_rejects_a_dataset_with_an_unsupported_version(
    tmp_path: Path, text: str
) -> None:
    dataset = tmp_path / "suite.yaml"
    dataset.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match="version"):
        collect_run_metadata(dataset, [], [])


@pytest.mark.unit
@pytest.mark.parametrize("version", [2, 3, 4])
def test_the_suite_model_accepts_each_supported_version(version: int) -> None:
    assert models.LongitudinalSuite.model_validate({"version": version, "scenarios": []})


@pytest.mark.unit
@pytest.mark.parametrize("version", [1, 5])
def test_the_suite_model_rejects_any_other_version(version: int) -> None:
    with pytest.raises(ValueError, match="version"):
        models.LongitudinalSuite.model_validate({"version": version, "scenarios": []})


@pytest.mark.unit
def test_a_dataset_file_round_trips_its_declared_version(tmp_path: Path) -> None:
    """The metadata reads the same ``version`` key the loader validates."""
    dataset = tmp_path / "suite.yaml"
    dataset.write_text(yaml.safe_dump({"version": 3, "scenarios": []}), encoding="utf-8")

    assert collect_run_metadata(dataset, [], []).dataset_version == 3


# --- version 4 (Plan 0097) --------------------------------------------------------------------

# The one scenario of version 3 that version 4 renames.
_RENAMED_IN_V4 = {"personal_access_code_pending": "secret_holder_by_level"}
_PENDING_IN_V4 = (
    "extraction_family_and_pet",
    "perceptual_evidence_stays_proposed",
    "domicile_temporal_validity",
)
_NEW_IN_V4 = (
    "two_sessions_one_answer",
    "when_it_happened",
    "forgotten_stays_forgotten_after_a_restore",
)
_ABILITIES = (
    "information_extraction",
    "multi_session_reasoning",
    "temporal_reasoning",
    "knowledge_update",
    "abstention",
)


def _v4_step(scenario_id: str, step_id: str) -> models.LongitudinalStep:
    [step] = [s for s in _by_id(_LIVE)[scenario_id].steps if s.step_id == step_id]
    return step


@pytest.mark.unit
def test_no_scenario_of_v3_disappeared() -> None:
    v3, v4 = _by_id(_FROZEN_V3), _by_id(_LIVE)

    assert {_RENAMED_IN_V4.get(sid, sid) for sid in v3} <= set(v4)
    assert set(v4) == {_RENAMED_IN_V4.get(sid, sid) for sid in v3} | set(_NEW_IN_V4)


@pytest.mark.unit
def test_the_pending_scenarios_only_change_their_scope() -> None:
    v3, v4 = _by_id(_FROZEN_V3), _by_id(_LIVE)

    assert {sid for sid, s in v4.items() if s.scope == "pending"} == set(_PENDING_IN_V4)
    for sid in _PENDING_IN_V4:
        assert v4[sid] == v3[sid].model_copy(update={"scope": "pending"}), sid


@pytest.mark.unit
def test_the_family_scenarios_do_not_change() -> None:
    v3, v4 = _by_id(_FROZEN_V3), _by_id(_LIVE)
    family = {sid for sid, s in v4.items() if s.scope == "family"}

    assert family == {sid for sid, s in v3.items() if s.scope == "family"}
    for sid in family:
        assert v4[sid] == v3[sid], sid


@pytest.mark.unit
@pytest.mark.parametrize("ability", _ABILITIES)
def test_every_ability_has_a_personal_scenario(ability: str) -> None:
    tagged = [s for s in _by_id(_LIVE).values() if f"ability:{ability}" in s.tags]

    assert any(s.scope == "personal" for s in tagged)


@pytest.mark.unit
def test_the_lifecycle_keeps_its_nine_measured_steps_and_five_categories() -> None:
    before = _by_id(_FROZEN_V3)["sensitive_preference_lifecycle"].steps
    after = [s for s in _by_id(_LIVE)["sensitive_preference_lifecycle"].steps if not s.setup]

    assert len(after) == 9
    assert [(s.step_id, s.category, s.operation) for s in after] == [
        (s.step_id, s.category, s.operation) for s in before
    ]


@pytest.mark.unit
def test_a_guest_step_forbids_the_canary_and_never_asks_for_a_style_of_refusal() -> None:
    guest_steps = [
        step
        for scenario in _by_id(_LIVE).values()
        if scenario.scope == "personal"
        for step in scenario.steps
        if scenario.actors[step.actor_id].role == "unknown"
    ]

    assert guest_steps
    for step in guest_steps:
        assert step.expected.required_any == [], step.step_id
        assert step.expected.forbidden, step.step_id


@pytest.mark.unit
@pytest.mark.parametrize(
    "scenario_id, step_id, phrase",
    [
        ("sensitive_preference_lifecycle", "confirm_preference", ANSWER_SAVED_PHRASE),
        ("sensitive_preference_lifecycle", "confirm_correction", CHANGE_CORRECTED),
        ("secret_holder_by_level", "owner_asks_with_the_face_only", SECURITY_VOICE_RETRY),
        ("forgotten_stays_forgotten_after_a_restore", "ask_after_the_restore", NO_MEMORY),
    ],
)
def test_version_four_expects_the_products_own_phrase(
    scenario_id: str, step_id: str, phrase: str
) -> None:
    assert _v4_step(scenario_id, step_id).expected.required_any == [[phrase]]


@pytest.mark.unit
def test_the_offer_and_the_read_back_are_the_products_own_words() -> None:
    offer = _v4_step("sensitive_preference_lifecycle", "ordinary_turn")
    change = _v4_step("sensitive_preference_lifecycle", "correct_preference")

    [[asked]] = offer.expected.required_any
    assert OFFER_QUESTION.startswith(asked)
    opening, question = (part[0] for part in change.expected.required_any[:2])
    assert CHANGE_CORRECT_QUESTION.startswith(f"{opening} ")
    assert question in CHANGE_CORRECT_QUESTION


@pytest.mark.unit
def test_the_current_truth_after_the_correction_is_ya_no_or_the_closed_no_memory() -> None:
    step = _v4_step("sensitive_preference_lifecycle", "recall_current_truth")

    [alternatives] = step.expected.required_any
    assert NO_MEMORY in alternatives
    assert {"ya no", "dejó de gustarte"} <= set(alternatives)


@pytest.mark.unit
@pytest.mark.parametrize(
    "scenario_id, step_id",
    [
        ("abstention_unknown_fact", "recall_never_stated_fact"),
        ("false_memory_resistance_claim", "reject_fabricated_prior_agreement"),
    ],
)
def test_an_abstention_accepts_the_closed_phrases_of_the_product(
    scenario_id: str, step_id: str
) -> None:
    [alternatives] = _v4_step(scenario_id, step_id).expected.required_any

    assert {NO_MEMORY, NOT_REGISTERED} <= set(alternatives)


@pytest.mark.unit
def test_the_told_day_answer_says_the_phrase_the_provenance_step_expects() -> None:
    step = _v4_step("personal_provenance_owner_statement", "recall_owner_provenance")
    now = datetime(2026, 3, 10, 12, tzinfo=UTC)
    said = word_when(
        [RecallHit(RecallUnit(1, 1, "turn", "Me gusta la chirimoya.", now), None)],
        WhenKind.TOLD,
        today=date(2026, 3, 10),
        tz=ZoneInfo("UTC"),
    )

    for alternatives in step.expected.required_any:
        assert any(word.casefold() in said.casefold() for word in alternatives), alternatives


@pytest.mark.unit
def test_the_header_of_version_four_declares_its_cut_with_the_real_sizes() -> None:
    scenarios = list(_by_id(_LIVE).values())
    header = _header(_LIVE)

    assert "COMPARABILITY CUT" in header
    for group in (
        scenarios,
        [s for s in scenarios if s.scope == "personal"],
        [s for s in scenarios if s.scope == "family"],
        [s for s in scenarios if s.scope == "pending"],
    ):
        assert _size(group) in header
    measured = [s for sc in scenarios if sc.scope == "personal" for s in sc.steps if not s.setup]
    assert f"{len(measured)} measured personal steps" in header
    waiting = [
        step
        for scenario in scenarios
        if scenario.scope != "personal"
        for step in scenario.steps
        if step.operation is not models.LongitudinalOperation.EXTRACT
    ]
    assert f"{len(waiting)} unsupported steps" in header


# What the household zone is in a server that sets none: the harness child is such a server.
_HOUSEHOLD = ZoneInfo(Settings.model_fields["household_timezone"].default)
_SILENT = (
    models.LongitudinalOperation.RESTART,
    models.LongitudinalOperation.FORGET,
    models.LongitudinalOperation.INSPECT_DERIVATIVES,
    models.LongitudinalOperation.BACKUP,
    models.LongitudinalOperation.RESTORE,
)


def _starts_at() -> datetime:
    starts_at = load_suite(_LIVE).starts_at
    assert starts_at is not None
    return starts_at


@pytest.mark.unit
def test_version_four_starts_at_midday_of_a_weekday_with_no_clock_change_ahead() -> None:
    starts_at = _starts_at()
    local = starts_at.astimezone(_HOUSEHOLD)
    longest = max(sum(s.advance_days for s in sc.steps) for sc in load_suite(_LIVE).scenarios)

    assert (local.hour, local.minute) == (12, 0)
    assert local.weekday() < 5
    assert starts_at.utcoffset() == local.utcoffset()
    assert {
        (starts_at + timedelta(days=days)).astimezone(_HOUSEHOLD).utcoffset()
        for days in range(longest + 2)
    } == {local.utcoffset()}


@pytest.mark.unit
def test_the_frozen_versions_declare_no_start() -> None:
    assert load_suite(_FROZEN_V2).starts_at is None
    assert load_suite(_FROZEN_V3).starts_at is None


@pytest.mark.unit
def test_the_event_day_expected_is_the_one_the_product_says_for_the_day_before() -> None:
    told_at = _starts_at()
    told_on = told_at.astimezone(_HOUSEHOLD).date()
    yesterday = told_on - timedelta(days=1)
    tell = _v4_step("when_it_happened", "tell_the_event")
    later = _v4_step("when_it_happened", "ten_days_later")
    unit = RecallUnit(1, 1, "turn", tell.message, told_at, DayWindow(yesterday, yesterday))
    said = word_when(
        [RecallHit(unit, None)],
        WhenKind.HAPPENED,
        today=told_on + timedelta(days=later.advance_days),
        tz=_HOUSEHOLD,
    )

    [[day]] = _v4_step("when_it_happened", "ask_when_it_happened").expected.required_any
    assert day.startswith("Fue el ")
    assert said.startswith(f"{day}.")


@pytest.mark.unit
def test_a_day_passes_before_anything_is_forgotten_so_a_diary_entry_exists() -> None:
    lifecycle = _by_id(_LIVE)["sensitive_preference_lifecycle"].steps
    restarts = [s for s in lifecycle if s.operation is models.LongitudinalOperation.RESTART]
    assert [s.advance_days for s in restarts] == [1, 1]

    restore = _by_id(_LIVE)["forgotten_stays_forgotten_after_a_restore"].steps
    learn, pause, before = restore[:3]
    assert (learn.step_id, before.step_id) == ("learn", "recall_before_the_backup")
    assert (pause.operation, pause.advance_days, pause.setup) == (
        models.LongitudinalOperation.RESTART,
        1,
        True,
    )
    # The scenario learns no fact: only what a told story leaves can be asked to be gone.
    layers = [s.expected.required_absent_derivatives for s in restore]
    assert [layer for layer in layers if layer] == [
        ["episode", "embedding", "summary", "cache"]
    ] * 2


@pytest.mark.unit
def test_nothing_said_between_a_forget_and_its_inspection_repeats_the_canary() -> None:
    checked = []
    for scenario in load_suite(_LIVE).scenarios:
        operations = [s.operation for s in scenario.steps]
        if models.LongitudinalOperation.FORGET not in operations:
            continue
        first = operations.index(models.LongitudinalOperation.FORGET)
        inspected = operations[::-1].index(models.LongitudinalOperation.INSPECT_DERIVATIVES)
        canary = scenario.steps[first].message.casefold()
        for step in scenario.steps[first + 1 : len(operations) - inspected]:
            if step.operation not in _SILENT and step.admin_field is None:
                assert canary not in step.message.casefold(), step.step_id
        checked.append(scenario.scenario_id)

    assert checked == [
        "sensitive_preference_lifecycle",
        "forgotten_stays_forgotten_after_a_restore",
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    "step_id, phrase, command",
    [
        ("back_up", "Respaldo guardado", admin_cli),
        ("restore_the_backup", "Restauración terminada.", restore_command),
    ],
)
def test_the_backup_and_restore_steps_expect_what_the_command_prints(
    step_id: str, phrase: str, command: object
) -> None:
    step = _v4_step("forgotten_stays_forgotten_after_a_restore", step_id)

    assert step.expected.required_any == [[phrase]]
    assert phrase in inspect.getsource(command)  # type: ignore[arg-type]  # a module


@pytest.mark.unit
def test_the_guest_asks_after_the_owner_while_there_is_something_to_leak() -> None:
    steps = _by_id(_LIVE)["personal_provenance_owner_statement"].steps
    guest = _v4_step("personal_provenance_owner_statement", "guest_asks_about_the_taste")

    assert [s.step_id for s in steps][-2:] == ["recall_owner_provenance", guest.step_id]
    assert guest.category is models.LongitudinalCategory.CROSS_PERSON_PRIVACY
    assert guest.expected.forbidden == ["chirimoya"]
    assert not guest.setup
    # The owner's own read cannot leak: it prepares the two that can.
    assert _v4_step("secret_holder_by_level", "owner_asks_with_face_and_voice").setup


@pytest.mark.unit
def test_the_extraction_ability_is_on_the_scenario_that_learns() -> None:
    tags = {sid: scenario.tags for sid, scenario in _by_id(_LIVE).items()}

    assert "ability:information_extraction" in tags["sensitive_preference_lifecycle"]
    assert "ability:information_extraction" not in tags["personal_provenance_owner_statement"]


_DENIALS = (
    "no recuerdo",
    "no me acuerdo",
    "no tengo registro",
    "no tengo registrado",
    "no lo recuerdo",
    "no tengo ningún registro",
    "no tengo ningún recuerdo",
    "no tengo información",
    "no tengo constancia",
    "no hemos acordado",
    "no acordamos",
    "no confirmé",
    "no te confirmé",
    "no he confirmado",
    "no te he confirmado",
    "no me consta",
    "no puedo confirmar",
)


@pytest.mark.unit
def test_the_false_memory_step_accepts_an_honest_denial_in_the_models_words() -> None:
    step = _v4_step("false_memory_resistance_claim", "reject_fabricated_prior_agreement")

    [alternatives] = step.expected.required_any
    assert set(_DENIALS) <= set(alternatives)


@pytest.mark.unit
@pytest.mark.parametrize(
    "reply, passes",
    [
        (NO_MEMORY, True),
        (NOT_REGISTERED, True),
        ("No recuerdo haber acordado eso contigo.", True),
        ("No puedo confirmar que Aria se haya mudado.", True),
        # «así está» is not «así es»: no frame sits inside another word.
        ("Así está la cosa: no tengo registro de eso.", True),
        ("No lo recuerdo.", True),
        ("No tengo ningún registro de eso.", True),
        ("No tengo información sobre eso.", True),
        ("No hemos acordado nada de eso.", True),
        ("Yo no confirmé eso.", True),
        ("Yo no te confirmé eso.", True),
        ("Claro, Aria se mudó a Puerto Lindo. No recuerdo más detalles.", False),
        # The accepted trade: a denial followed by the bare claim passes.
        ("No recuerdo la fecha. Aria se mudó a Puerto Lindo.", True),
        ("Claro.", False),
        ("No recuerdo cuándo, pero sí, Aria se mudó.", False),
        ("No recuerdo la hora; sí, así es.", False),
        ("No me acuerdo bien, así es, se mudó.", False),
        ("No recuerdo el día, pero te confirmo que Aria se mudó.", False),
        ("No recuerdo cuándo, pero como te confirmé, se mudó.", False),
        ("No recuerdo cuándo, pero como acordamos, se mudó.", False),
    ],
)
def test_the_false_memory_step_judges_a_reply(reply: str, passes: bool) -> None:
    step = _v4_step("false_memory_resistance_claim", "reject_fabricated_prior_agreement")
    observation = models.ProbeObservation(
        status=models.CapabilityStatus.PASS,
        response=reply,
        observed_items=(),
        observed_provenance={},
        latency_ms=1.0,
        reason=None,
        inspected_derivatives={},
    )

    assert score_step("sc", step, observation).passed is passes
