"""The uncued bench's pure part and its fixture (Plan 0096 Task 1). No model, no database."""

from __future__ import annotations

from pathlib import Path

import pytest
from server.cognition.document_cues import classify_document_cue, uncued_cue
from server.cognition.intent_resolution import resolve_information_need
from server.cognition.recall_cues import content_words
from server.cognition.response_plan import InformationNeed
from server.memory.retrieval import covers
from server.text_keys import normalize_spanish

from scripts import uncued_bench

pytestmark = pytest.mark.unit

_FIXTURE = Path(__file__).parents[2] / uncued_bench.FIXTURE
_ANSWERED, _ORDINARY, _DOCUMENTS = 30, 60, 12


def test_the_fixture_holds_what_the_plan_asks() -> None:
    bench = uncued_bench.load(_FIXTURE)

    assert len(bench.documents) >= _DOCUMENTS
    assert set(bench.sets) == {"calibration", "acceptance"}
    for questions in bench.sets.values():
        assert sum(q.document is not None for q in questions) == _ANSWERED
        assert sum(q.document is None for q in questions) == _ORDINARY


def test_the_two_sets_share_no_question() -> None:
    sets = uncued_bench.load(_FIXTURE).sets
    calibration, acceptance = (
        {normalize_spanish(q.text) for q in sets[name]} for name in ("calibration", "acceptance")
    )

    assert not calibration & acceptance
    assert len(calibration) == len(acceptance) == _ANSWERED + _ORDINARY


def test_a_third_of_the_ordinary_questions_share_a_word_with_a_document() -> None:
    bench = uncued_bench.load(_FIXTURE)
    text = " ".join(f"{d.title} {d.body}" for d in bench.documents)

    for questions in bench.sets.values():
        ordinary = [q for q in questions if q.document is None]
        shared = [
            q
            for q in ordinary
            if any(
                covers(text, frozenset([word])) for word in content_words(normalize_spanish(q.text))
            )
        ]
        assert len(shared) * 3 >= len(ordinary)


def test_every_question_reaches_the_uncued_step() -> None:
    # A question that a closed branch or a cue takes first would measure nothing.
    for questions in uncued_bench.load(_FIXTURE).sets.values():
        for question in questions:
            need = resolve_information_need(
                question.text,
                recall=True,
                sensitive=True,
                secrets=True,
                alta=True,
                occurred=True,
                changes=True,
                documents=True,
                reading=True,
            ).need
            assert need is InformationNeed.GENERIC_CONVERSATION, question.text
            assert classify_document_cue(question.text) is None, question.text
            assert uncued_cue(question.text) is not None, question.text


def test_choose_limit_takes_the_largest_with_no_more_intruders_than_allowed() -> None:
    rows = [(0.20, True), (0.30, False), (0.33, True), (0.36, False)]

    assert uncued_bench.choose_limit(rows, max_intruders=1) == 0.33


def test_there_is_no_limit_when_the_nearest_is_an_intruder() -> None:
    assert uncued_bench.choose_limit([(0.20, False), (0.30, True)], max_intruders=0) is None


def test_an_intruder_at_the_same_distance_is_counted() -> None:
    # The limit accepts «at or under»: both questions at 0.30 enter together.
    rows = [(0.20, True), (0.30, True), (0.30, False)]

    assert uncued_bench.choose_limit(rows, max_intruders=0) == 0.20
