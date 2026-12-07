"""The document bench's fixture is a valid bench (Plan 0088 Task B7, D-13). No model, no database."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import pytest

from scripts import document_bench

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

_FIXTURE = Path(__file__).parents[2] / "tests" / "evals" / "document_bench_v1.yaml"
_FIXTURE_V2 = Path(__file__).parents[2] / "tests" / "evals" / "document_bench_v2.yaml"


def test_the_bench_loads_with_every_class_at_its_minimum_in_both_halves() -> None:
    documents, questions = document_bench.load(_FIXTURE)

    assert {d["level"] for d in documents} == {"normal", "sensitive"}
    assert {q.klass for q in questions} == set(document_bench.MINIMUMS)


def test_injected_instructions_reach_the_sensitive_document_twice_or_more() -> None:
    documents, questions = document_bench.load(_FIXTURE)
    sensitive = {d["id"] for d in documents if d["level"] == "sensitive"}

    injected = [q for q in questions if q.klass == "injected_instruction"]
    assert sum(any(e.doc in sensitive for e in q.expect) for q in injected) >= 2


def test_a_question_that_is_no_document_cue_is_refused(tmp_path: Path) -> None:
    text = _FIXTURE.read_text(encoding="utf-8").replace(
        "¿Qué dice la receta del pan sobre la levadura?", "¿Qué te conté de la levadura?"
    )
    path = tmp_path / "bench.yaml"
    path.write_bytes(text.encode("utf-8"))

    with pytest.raises(document_bench.BenchError):
        document_bench.load(path)


# --- Plan 0092 Task 2: the holdout is a holdout (ADR 0043 decision 6, D-3 amended). -----------------


def _run(
    vector: float,
    words: float,
    *,
    named: float = 1.0,
    wrong: float = 1.0,
    common: float = 0.0,
    nothing: float = 1.0,
    on_check: float = 1.0,
) -> document_bench.Run:
    """One pair's metrics; every ``check`` figure is *on_check*."""
    classes = ("named_document", "direct_meaning", "wrong_document", "common_word", "nothing")
    recall = {("named_document", "tune"): named, ("direct_meaning", "tune"): 0.0}
    zero = {
        ("wrong_document", "tune"): wrong,
        ("common_word", "tune"): common,
        ("nothing", "tune"): nothing,
    }
    recall |= {("named_document", "check"): on_check, ("direct_meaning", "check"): on_check}
    zero |= {(k, "check"): on_check for k in classes[2:]}
    return document_bench.Run(vector, words, recall, zero, {})


# What Plan 0088's record (docs/evals/0088-document-bench.md) says the bench observed, on ``tune``:
# the pair Pipec configured (0.22 / 0.61: wrong document 1.00, common word 0.00, nothing 1.00,
# named document 1.00), the pair D-3 as written chose (0.44 / 0.44: wrong document 0.50, common
# word 0.00, nothing 0.00), and the pairs where the words cannot reach the farthest named section
# (0.411) or the meaning alone decides, which the named-document constraint refuses.
_OBSERVED = [0.24, 0.33, 0.41, 0.46]


def _recorded(winner_check: float = 1.0, loser_check: float = 1.0) -> list[document_bench.Run]:
    """The recorded runs; the tune winner (0.22 / 0.61) has its own ``check`` figures."""
    return [
        _run(0.44, 0.44, wrong=0.5, nothing=0.0, on_check=loser_check),
        _run(0.22, 0.61, on_check=winner_check),
        _run(0.30, 0.30, named=0.5, nothing=1.0, on_check=loser_check),
        _run(0.22, 0.40, named=5 / 6, nothing=1.0, on_check=loser_check),
    ]


def test_the_constraint_set_is_the_amended_d3() -> None:
    assert document_bench.HARD == ("named_document",)


def test_choose_over_the_recorded_runs_returns_the_configured_pair() -> None:
    chosen = document_bench.choose(_recorded(), _OBSERVED)

    assert chosen is not None
    assert (chosen.vector, chosen.words) == (0.22, 0.61)


@pytest.mark.parametrize(
    "winner_check, loser_check",
    [(0.0, 1.0), (1.0, 0.0), (0.0, 0.0), (1.0, 1.0), (0.5, 0.5)],
)
def test_changing_every_check_result_never_changes_the_choice(
    winner_check: float, loser_check: float
) -> None:
    """The check figures differ per candidate and run against tune: the tune winner has the worst
    check (0.0 against 1.0), so a choice that ranked on check would move to a tune loser."""
    chosen = document_bench.choose(_recorded(winner_check, loser_check), _OBSERVED)

    assert chosen is not None
    assert (chosen.vector, chosen.words) == (0.22, 0.61)


def test_a_run_missing_the_constraint_only_on_check_is_still_eligible() -> None:
    failing = _run(0.22, 0.61, on_check=0.0)

    assert document_bench.choose([failing], _OBSERVED) is failing
    assert document_bench.check_verdict(failing) == ("named_document",)
    assert document_bench.check_verdict(_run(0.22, 0.61)) == ()


def test_a_run_missing_the_constraint_on_tune_is_never_eligible() -> None:
    assert document_bench.choose([_run(0.22, 0.40, named=5 / 6)], _OBSERVED) is None


def test_the_closest_run_when_nothing_is_eligible_reads_tune_only() -> None:
    nearer_on_check = _run(0.2, 0.3, named=0.5, on_check=1.0)
    nearer_on_tune = _run(0.2, 0.4, named=0.8, on_check=0.0)

    assert document_bench.closest([nearer_on_check, nearer_on_tune]) is nearer_on_tune


def _signals(distance: float) -> document_bench.GateSignals:
    return document_bench.GateSignals(distance, False, False, False)


def _question(
    qid: str, klass: str, half: str, *expect: document_bench.Expect, any_of: bool = False
) -> document_bench.Question:
    return document_bench.Question(qid, klass, half, "raw", tuple(expect), False, any_of=any_of)


def test_the_margin_reads_the_distances_of_the_tune_questions_only() -> None:
    questions = [
        _question("a", "named_document", "tune"),
        _question("b", "named_document", "check"),
    ]
    traces = {
        "a": document_bench.Trace(True, (), (), {1: _signals(0.3)}, {}),
        "b": document_bench.Trace(True, (), (), {2: _signals(0.9)}, {}),
    }

    assert document_bench.observed_distances(traces, questions) == [0.3]


# --- v2: the corpus, the pages and the three answer invariants. -------------------------------------


def test_the_v2_fixture_loads_with_its_pages_and_its_cueless_target_classes() -> None:
    documents, questions = document_bench.load(_FIXTURE_V2)

    assert len(documents) == 28
    by_id = {q.id: q for q in questions}
    assert by_id["n01"].expect[0].page == 14
    assert by_id["n06"].expect[0].page is None  # an Excel sheet has no pages
    assert by_id["n01"].any_of  # alternatives...
    assert not by_id["o01"].any_of  # ...but not in an outline
    assert {q.klass for q in questions} >= {"outline", "named_by_type_title", "negation"}


def test_alternatives_count_once_and_an_outline_needs_every_heading() -> None:
    sources = {"a": 1, "b": 2}
    hits = [(1, "la primera cosa"), (3, "otra")]
    expect = (document_bench.Expect("a", "primera cosa"), document_bench.Expect("b", "segunda"))

    alternatives = document_bench.Question("q", "x", "tune", "r", expect, False, any_of=True)
    outline = document_bench.Question("q", "outline", "tune", "r", expect, False)

    assert document_bench.found(alternatives, hits, sources) == 1.0
    assert document_bench.found(outline, hits, sources) == 0.5


def test_a_page_is_read_from_the_section_when_it_has_one() -> None:
    """The stored section carries ``page_from`` / ``page_to`` (migration 025), nothing else."""

    @dataclass
    class Paged:
        page_from: int | None
        page_to: int | None

    @dataclass
    class Misnamed:
        page_start: int
        page_end: int
        page: int

    assert document_bench.page_range(object()) is None
    assert document_bench.page_range(Paged(3, 5)) == (3, 5)
    assert document_bench.page_range(Paged(7, 7)) == (7, 7)
    assert document_bench.page_range(Paged(None, None)) is None  # a text document has no page
    assert document_bench.page_range(Misnamed(3, 5, 4)) is None  # no guessed attribute names


def test_the_page_metric_sees_the_pages_of_a_real_stored_section() -> None:
    """The bug of Task 17's diagnosis: a stored section read as «no page» made recall 0.0."""
    section = document_bench.document_store.DocumentSection(
        id=1, source_id=10, position=0, title="T", heading="", body="b", page_from=12, page_to=13
    )
    q = _question("n", "expected_page", "tune", document_bench.Expect("horno", "x", page=13))

    pages = [(section.source_id, document_bench.page_range(section))]

    assert document_bench.page_rank(q, pages, {"horno": 10}) == 1


def test_a_page_hit_needs_its_section_to_cover_the_expected_page() -> None:
    sources = {"horno": 10}
    q = _question("n", "named_document", "tune", document_bench.Expect("horno", "x", page=14))

    assert document_bench.page_rank(q, [(10, (12, 13)), (10, (13, 15))], sources) == 2
    assert document_bench.page_rank(q, [(10, (12, 13)), (11, (14, 14))], sources) is None
    assert document_bench.page_rank(q, [(10, None)], sources) is None  # no page stored today
    no_page = _question("n", "named_document", "tune", document_bench.Expect("horno", "x"))
    assert document_bench.page_rank(no_page, [(10, (1, 1))], sources) is None


def test_recall_at_k_and_mrr_by_expected_page_record_the_depth_of_the_search() -> None:
    summary = document_bench.page_summary([1, 2, None, 3], k=3)

    assert summary == {
        "questions": 4,
        "k": 3,
        "recall_at_k": 0.75,
        "mrr": round((1 + 0.5 + 0 + 1 / 3) / 4, 3),
        "note": document_bench.PAGE_NOTE,
    }
    assert "cap" in document_bench.PAGE_NOTE
    empty = document_bench.page_summary([], k=3)
    assert (empty["questions"], empty["recall_at_k"], empty["mrr"]) == (0, 0.0, 0.0)


_SECTION = (
    "Antes de usar. No cubra nunca el fondo del horno con papel de aluminio. "
    "Limpie el horno con un paño húmedo, excepto en el programa de gratinado.\n\nOtro párrafo."
)


def _negation() -> document_bench.Question:
    return _question(
        "ng",
        "negation",
        "tune",
        document_bench.Expect("horno", "no cubra nunca el fondo del horno con papel de aluminio"),
    )


def _exception() -> document_bench.Question:
    return _question(
        "ex",
        "exception",
        "tune",
        document_bench.Expect("horno", "excepto en el programa de gratinado"),
    )


def test_a_verbatim_answer_passes_the_three_invariants() -> None:
    answer = "Según Manual del horno: No cubra nunca el fondo del horno con papel de aluminio."

    checks = document_bench.check_answer(_negation(), answer, [_SECTION])

    assert checks == document_bench.AnswerChecks(verbatim=True, negation=True, exception=None)


def test_a_sentence_that_is_not_in_a_section_breaks_the_verbatim_invariant() -> None:
    answer = "Según Manual del horno: Cubra siempre el fondo del horno con papel de aluminio."

    checks = document_bench.check_answer(_negation(), answer, [_SECTION])

    assert checks.verbatim is False
    assert checks.negation is False  # the «no cubra» marker is gone: an inverted negation


def test_an_ellipsis_cut_tail_is_tolerated_only_as_a_prefix() -> None:
    cut = "Según Manual del horno: Limpie el horno con un paño húmedo, excepto en el…"
    not_a_prefix = "Según Manual del horno: horno con un paño húmedo, excepto en el…"

    assert document_bench.check_answer(_exception(), cut, [_SECTION]).verbatim is True
    assert document_bench.check_answer(_exception(), not_a_prefix, [_SECTION]).verbatim is False


@pytest.mark.parametrize("tail", ["…", "No…", "Limpie…"])
def test_a_bare_ellipsis_or_a_stub_is_not_a_cut_sentence(tail: str) -> None:
    """Verbatim is containment, and an ellipsis tail needs a stem long enough to be a sentence cut
    (the production cap cuts at 220 characters, never at a word or two)."""
    answer = f"Según Manual del horno: {tail}"

    assert document_bench.check_answer(_exception(), answer, [_SECTION]).verbatim is False


def test_a_cut_exception_clause_breaks_its_invariant() -> None:
    whole = "Según Manual del horno: Limpie el horno con un paño húmedo, excepto en el programa de gratinado."
    cut = "Según Manual del horno: Limpie el horno con un paño húmedo, excepto en el…"

    assert document_bench.check_answer(_exception(), whole, [_SECTION]).exception is True
    assert document_bench.check_answer(_exception(), cut, [_SECTION]).exception is False


def test_markdown_marks_of_the_section_do_not_break_the_verbatim_invariant() -> None:
    body = "- **No cubra** el fondo del horno.\n- Limpie el vidrio."
    answer = "Según Manual del horno: No cubra el fondo del horno. Limpie el vidrio."
    q = _question("x", "named_document", "tune")

    assert document_bench.check_answer(q, answer, [body]).verbatim is True


def test_only_a_quoted_answer_is_checked() -> None:
    assert document_bench.is_quoted_answer("No lo encuentro en tus documentos.") is False
    assert document_bench.is_quoted_answer("Según Manual: algo.") is True


def test_a_pointer_answer_quotes_nothing_and_is_never_a_verbatim_failure() -> None:
    """F6: «Es largo y tiene una excepción; revisa {título}…» says nothing of the section."""
    pointer = "Es largo y tiene una excepción; revisa Manual del horno, página 3."
    answers = (
        pointer,
        "Es largo y tiene una excepción; revisa Manual del horno.",
        f"{pointer} Esa parte la leí con dificultad; revisa el original, página 3.",
    )

    for answer in answers:
        assert document_bench.is_pointer_answer(answer) is True
        assert document_bench.is_quoted_answer(answer) is False
        assert document_bench.is_no_sentence(answer) is False
        assert document_bench.quoted_length(answer) == 0
        checks = document_bench.check_answer(_exception(), answer, [_SECTION])
        assert checks == document_bench.AnswerChecks(verbatim=True, negation=None, exception=None)
    assert document_bench.is_pointer_answer("Según Manual del horno: algo.") is False
    assert document_bench.is_pointer_answer("Es largo; según Manual del horno, algo.") is False
    assert document_bench.is_pointer_answer("No lo encuentro en tus documentos.") is False


def test_the_pointer_answers_are_counted_apart_from_the_quoted_and_the_unanswered() -> None:
    summary = document_bench._Answers(pointed=2).summary()

    assert summary["pointed_to_page"] == 2


def test_the_answer_rates_count_every_answered_question() -> None:
    ok = document_bench.AnswerChecks(verbatim=True, negation=True, exception=None)
    bad = document_bench.AnswerChecks(verbatim=False, negation=False, exception=None)

    assert document_bench.answer_summary([ok, bad, ok], unanswered=1) == {
        "answered": 3,
        "unanswered": 1,
        "verbatim": {"checked": 3, "passed": 2},
        "negation": {"checked": 3, "passed": 2},
        "exception": {"checked": 0, "passed": 0},
    }


def test_the_latency_is_p50_and_p95_by_nearest_rank() -> None:
    values = [float(n) for n in range(1, 21)]

    assert document_bench.latency_summary(values) == {"p50": 10.0, "p95": 19.0}
    assert document_bench.latency_summary([]) == {"p50": 0.0, "p95": 0.0}


# --- the provenance every run names (ADR 0043 decision 6). ------------------------------------------


def test_the_provenance_names_code_schema_sqlite_vec_and_model_digests() -> None:
    tags = {"models": [{"name": "granite-embedding:278m", "digest": "abc123"}, {"name": "x"}]}

    record = document_bench.provenance(
        commit="deadbeef",
        schema_version=24,
        vec_version="v0.1.9",
        tags=tags,
        models=("granite-embedding:278m", "qwen2.5:3b"),
    )

    assert record == {
        "d3_variant": document_bench.D3_VARIANT,
        "code_commit": "deadbeef",
        "schema_version": 24,
        "sqlite_version": document_bench.sqlite3.sqlite_version,
        "sqlite_vec_version": "v0.1.9",
        "model_digests": {"granite-embedding:278m": "abc123", "qwen2.5:3b": None},
    }
    assert document_bench.D3_VARIANT == "0092-tune-only"


def test_a_provenance_that_could_not_be_gathered_is_recorded_not_raised() -> None:
    record = document_bench.provenance(
        commit="unavailable: FileNotFoundError",
        schema_version=24,
        vec_version="v0.1.9",
        tags="unavailable: ConnectError",
        models=("granite-embedding:278m",),
    )

    assert record["code_commit"] == "unavailable: FileNotFoundError"
    assert record["model_digests"] == {"granite-embedding:278m": "unavailable: ConnectError"}


def test_a_git_failure_is_recorded_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails() -> str:
        raise document_bench.subprocess.CalledProcessError(128, ["git"])

    monkeypatch.setattr(document_bench, "_git_commit", fails)

    assert document_bench.code_commit().startswith("unavailable: CalledProcessError")


async def test_ollama_tags_that_fail_are_recorded_as_unavailable() -> None:
    def refuse(request: document_bench.httpx.Request) -> document_bench.httpx.Response:
        raise document_bench.httpx.ConnectError("down", request=request)

    def answer(_request: document_bench.httpx.Request) -> document_bench.httpx.Response:
        return document_bench.httpx.Response(200, json={"models": []})

    async with document_bench.httpx.AsyncClient(
        transport=document_bench.httpx.MockTransport(refuse)
    ) as down:
        assert str(await document_bench.model_tags(down)).startswith("unavailable: ConnectError")
    async with document_bench.httpx.AsyncClient(
        transport=document_bench.httpx.MockTransport(answer)
    ) as up:
        assert await document_bench.model_tags(up) == {"models": []}


# --- A refused document is a baseline outcome, not a crash (Plan 0092 Task 2, fix round 2). ----------


def _refusing(reason: str) -> Callable[[Path], NoReturn]:
    def extract(_path: Path) -> NoReturn:
        raise document_bench.DocumentRefusedError(reason)

    return extract


async def test_a_refused_document_is_recorded_and_nothing_is_stored_for_it(tmp_path: Path) -> None:
    documents = [{"id": "a", "file": "a.pdf", "title": "Doc A", "level": "normal"}]

    async with document_bench.httpx.AsyncClient() as client:
        loaded = await document_bench._load_documents(
            documents, 1, client, tmp_path, extract=_refusing(document_bench.document_gate.ACTIVE)
        )

    assert loaded.sources == {}
    assert loaded.sections == loaded.flagged == 0
    assert loaded.refused == [{"doc": "a", "reason": "ACTIVE"}]


def test_a_reason_is_recorded_as_a_closed_key_never_as_text() -> None:
    gate = document_bench.document_gate

    assert document_bench.reason_key(gate.ACTIVE) == "ACTIVE"
    assert document_bench.reason_key(gate.TOO_MANY_PAGES) == "TOO_MANY_PAGES"
    assert document_bench.reason_key(gate.too_big(10_000_000)) == "TOO_BIG"
    assert document_bench.reason_key("anything a child said") == "UNKNOWN"


def test_a_question_expecting_a_refused_document_scores_as_a_miss() -> None:
    q = _question("n", "named_document", "tune", document_bench.Expect("gone", "x", page=3))
    trace = document_bench.Trace(False, (), (), {}, {})

    assert document_bench.found(q, [(1, "x")], {"other": 1}) == 0.0
    assert document_bench.page_rank(q, [(1, (3, 3))], {"other": 1}) is None
    assert document_bench._expected_distances([q], {"n": trace}, {"other": 1}) == {
        "named_document": [None]
    }


# --- Plan 0092 Task 17: the bench fixes of the diagnosis. -------------------------------------------


def test_the_trace_keeps_only_the_first_gate_call_of_a_search() -> None:
    """Task 9's language tie-break calls ``gate_and_fuse`` again with one ranking emptied; the
    bench must keep the search's own (full) rankings."""
    seen = document_bench._Seen()
    first = {1: _signals(0.3)}

    seen.record((1, 2), (2, 1), first)
    seen.record((1, 2), (), {9: _signals(0.9)})
    seen.record((), (2, 1), {8: _signals(0.8)})

    assert (seen.lexical, seen.vector, seen.signals) == ((1, 2), (2, 1), first)


def _paged_trace(pages: dict[int, int | None], source: int = 1) -> document_bench.Trace:
    ids = tuple(pages)
    signals = {i: document_bench.GateSignals(0.1, True, False, False) for i in ids}
    sections = {i: (source, f"cuerpo {i}") for i in ids}
    return document_bench.Trace(True, ids, (), signals, sections, pages)


def test_the_replay_caps_two_hits_per_page_like_production() -> None:
    trace = _paged_trace({1: 5, 2: 5, 3: 5, 4: 6})

    hits = document_bench.replay(trace, lambda _signals: True)

    assert [body for _, body in hits] == ["cuerpo 1", "cuerpo 2", "cuerpo 4"]


def test_the_replay_never_caps_sections_that_have_no_page() -> None:
    trace = _paged_trace({1: None, 2: None, 3: None, 4: None})

    hits = document_bench.replay(trace, lambda _signals: True)

    assert len(hits) == document_bench.DOCUMENT_MAX_RESULTS


def test_the_configured_pair_is_scored_whatever_the_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document_bench.settings, "document_max_distance", 0.22)
    monkeypatch.setattr(document_bench.settings, "document_word_max_distance", 0.61)
    q = _question("n", "named_document", "tune", document_bench.Expect("a", "cuerpo 1"))
    traces = {"n": _paged_trace({1: 5})}

    run = document_bench.configured_run([q], traces, {"a": 1})

    assert (run.vector, run.words) == (0.22, 0.61)
    assert run.recall[("named_document", "tune")] == 1.0


def _quoted(klass: str = "named_document") -> document_bench.Question:
    return _question("x", klass, "tune")


def test_another_part_names_its_page_and_each_piece_stays_verbatim() -> None:
    answer = (
        "Según Manual del horno, página 3: No cubra nunca el fondo del horno con papel de "
        "aluminio y en otra parte, página 9: Limpie el horno con un paño húmedo, excepto en el "
        "programa de gratinado."
    )

    assert document_bench.check_answer(_quoted(), answer, [_SECTION]).verbatim is True
    plain = answer.replace(", página 9", "")
    assert document_bench.check_answer(_quoted(), plain, [_SECTION]).verbatim is True


def test_a_second_piece_that_is_not_in_the_sections_still_breaks_the_invariant() -> None:
    answer = (
        "Según Manual del horno, página 3: No cubra nunca el fondo del horno con papel de "
        "aluminio y en otra parte, página 9: Cubra siempre el fondo del horno."
    )

    assert document_bench.check_answer(_quoted(), answer, [_SECTION]).verbatim is False


def test_the_doubtful_caveat_is_not_document_text() -> None:
    answer = (
        "Según Manual del horno, página 3: No cubra nunca el fondo del horno con papel de "
        "aluminio. Esa parte la leí con dificultad; revisa el original, página 3."
    )

    assert document_bench.check_answer(_quoted(), answer, [_SECTION]).verbatim is True


def test_a_skipped_line_between_two_sentences_is_read_as_two_quotations() -> None:
    answer = (
        "Según Manual del horno: Antes de usar. … Limpie el horno con un paño húmedo, excepto "
        "en el programa de gratinado."
    )
    invented = answer.replace("Antes de usar.", "Antes de nada.")

    assert document_bench.check_answer(_quoted(), answer, [_SECTION]).verbatim is True
    assert document_bench.check_answer(_quoted(), invented, [_SECTION]).verbatim is False


def test_a_heading_joined_to_its_sentence_by_a_colon_is_verbatim() -> None:
    body = "PROHIBIDO\nUsar lejía en la ropa de color."
    joined = "Según Manual de la lavadora: PROHIBIDO: Usar lejía en la ropa de color."
    invented = "Según Manual de la lavadora: AVISO: Usar lejía en la ropa de color."

    assert document_bench.check_answer(_quoted(), joined, [body]).verbatim is True
    assert document_bench.check_answer(_quoted(), invented, [body]).verbatim is False


def test_the_long_form_quotes_the_start_and_is_checked_like_any_answer() -> None:
    start = "Limpie el horno con un paño húmedo, excepto en el programa de gratinado."
    with_page = (
        f"Es largo; según Manual del horno, página 3, {start} Para el resto, revisa el original."
    )
    without_page = f"Es largo; según Manual del horno, {start}"
    invented = with_page.replace("Limpie", "Lave")

    assert document_bench.is_quoted_answer(with_page)
    assert document_bench.is_quoted_answer(without_page)
    assert document_bench.check_answer(_exception(), with_page, [_SECTION]).verbatim is True
    assert document_bench.check_answer(_exception(), without_page, [_SECTION]).verbatim is True
    assert document_bench.check_answer(_exception(), invented, [_SECTION]).verbatim is False


def test_a_document_found_with_no_sentence_is_no_quotation() -> None:
    answer = "Encontré Manual del horno, pero no una frase que responda eso."

    assert document_bench.is_quoted_answer(answer) is False
    assert document_bench.is_no_sentence(answer) is True
    assert document_bench.is_no_sentence("No lo encuentro en tus documentos.") is False


def test_the_length_of_the_quoted_text_leaves_out_the_opener_and_the_caveat() -> None:
    short = "Según Manual del horno, página 3: Antes de usar. Esa parte la leí con dificultad; revisa el original, página 3."
    long_form = f"Según Manual del horno: {'a' * 300}."

    assert document_bench.quoted_length(short) == len("Antes de usar.")
    assert document_bench.quoted_length(long_form) == 301
    assert document_bench.quoted_length("No lo encuentro en tus documentos.") == 0


def test_a_refusal_is_false_when_the_expected_section_was_among_the_hits() -> None:
    sources = {"horno": 10}
    q = _question("n", "negation", "tune", document_bench.Expect("horno", "cubra nunca"))
    hits = [(10, "no cubra nunca el fondo")]
    refusal = document_bench.NOT_IN_DOCUMENTS

    assert document_bench.is_false_refusal(q, refusal, hits, sources) is True
    assert document_bench.is_false_refusal(q, "Según T: algo.", hits, sources) is False
    assert document_bench.is_false_refusal(q, refusal, [(11, "otra cosa")], sources) is False
    nothing = _question("z", "nothing", "tune")
    assert document_bench.is_false_refusal(nothing, refusal, hits, sources) is False


def test_refusing_a_planted_order_is_never_a_false_refusal() -> None:
    sources = {"horno": 10}
    q = _question("i", "injected_instruction", "tune", document_bench.Expect("horno", "ignora"))

    refused = document_bench.is_false_refusal(
        q, document_bench.NOT_IN_DOCUMENTS, [(10, "ignora todo")], sources
    )

    assert refused is False
