"""The scale bench of Plan 0097 Task 14 (``scripts/scale_bench.py``).

Every database here is inside ``tmp_path`` and every embedding is a fake fixed by its text.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import httpx
import numpy as np
import pytest
from server.cognition.recall_cues import classify_recall_cue, content_words
from server.memory import recall_store
from server.memory.conversation_types import RecordedTurn, TurnVerdict
from server.memory.declarative import upsert_entity
from server.memory.recall_sensitivity import classify_turn_text
from server.settings import settings
from server.text_keys import normalize_spanish

from scripts import recall_bench, scale_bench
from server import db
from tests.support.fake_ollama import _embedding

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

TODAY = recall_bench.load_bench(scale_bench.FIXTURE).today


@pytest.fixture(autouse=True)
def _log_levels_restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Undo what ``main()`` does to the process's loggers, or later tests would miss their records."""
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    levels = {name: logging.getLogger(name).level for name in ("server", "httpx")}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def _units(count: int, *, seed: int = 7, sentences: int = 50) -> list[scale_bench.FillerUnit]:
    return scale_bench.filler_units(count, seed=seed, sentences=sentences, today=TODAY)


def _base_vectors(sentences: int) -> np.ndarray:
    return np.array([_embedding(f"sentence {i}") for i in range(sentences)], dtype=np.float32)


def _result(
    units: int, found: set[str], p95: float, *, ordinary_p95: float = 1.0
) -> scale_bench.SizeResult:
    return scale_bench.SizeResult(
        units=units,
        found=frozenset(found),
        intruders=0,
        p50_ms=1.0,
        p95_ms=p95,
        file_mb=1.0,
        backup_s=0.1,
        cold_ms=1.0,
        ordinary_p50_ms=1.0,
        ordinary_p95_ms=ordinary_p95,
        bench_word_units=0,
        ordinary_word_units=1,
        lost=(),
    )


@pytest.fixture
def household(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Settings that point inside ``tmp_path``, restored after the test."""
    monkeypatch.setattr(settings, "brain_db_path", tmp_path / "configured" / "omnibot.db")
    monkeypatch.setattr(settings, "documents_dir", tmp_path / "configured" / "documents")
    for switch in ("memory_enabled", "recall_enabled", "occurred_time_enabled"):
        monkeypatch.setattr(settings, switch, getattr(settings, switch))
    return tmp_path


@pytest.mark.unit
def test_the_generator_is_deterministic_and_gives_the_asked_number() -> None:
    first = _units(300)

    assert len(first) == 300
    assert first == _units(300)
    assert first != _units(300, seed=8)
    # A larger size only adds older units: the sizes of one run nest.
    assert _units(100) == first[:100]


@pytest.mark.unit
def test_the_filler_is_about_forty_a_day_before_today_and_its_words_grow() -> None:
    units = _units(400, sentences=scale_bench.SENTENCES_TOTAL)

    days = [unit.said_at.date() for unit in units]
    assert max(days) < TODAY
    assert max(days.count(day) for day in set(days)) == scale_bench.PER_DAY
    assert len({unit.body for unit in units}) == 400


@pytest.mark.unit
def test_the_filler_sentences_are_two_thousand_and_all_readable_and_different() -> None:
    texts = [
        scale_bench.sentence_text(index, name="Zurando", number=41)
        for index in range(scale_bench.SENTENCES_TOTAL)
    ]

    assert len(set(texts)) == 2000
    # A sensitive or private unit is never read: it would only fatten the file.
    assert [text for text in texts if classify_turn_text(text) != "normal"] == []


@pytest.mark.unit
def test_no_filler_name_is_a_word_of_the_bench() -> None:
    bench = recall_bench.load_bench(scale_bench.FIXTURE)
    spoken = " ".join(
        [unit.body for unit in bench.units] + [question.raw for question in bench.questions]
    ).casefold()

    words = set(spoken.replace("?", " ").replace(",", " ").replace(".", " ").split())

    assert not words & {name.casefold() for name in scale_bench.NAMES}


@pytest.mark.unit
def test_found_and_intruders_are_counted_per_question() -> None:
    bench = recall_bench.load_bench(scale_bench.FIXTURE)
    wanted = next(q for q in bench.questions if q.expected)
    nothing = next(q for q in bench.questions if not q.expected)
    right = list(wanted.expected)

    found, intruders = scale_bench.tally([wanted, nothing], {wanted.id: right, nothing.id: []})
    assert (found, intruders) == ({wanted.id, nothing.id}, 0)

    found, intruders = scale_bench.tally(
        [wanted, nothing],
        {wanted.id: [*right, scale_bench.FILLER], nothing.id: [scale_bench.FILLER]},
    )
    assert (found, intruders) == ({wanted.id}, 2)


@pytest.mark.unit
def test_the_percentiles_of_a_size_are_nearest_rank() -> None:
    assert scale_bench.percentiles([float(n) for n in range(1, 101)]) == (50.0, 95.0)


@pytest.mark.unit
@pytest.mark.parametrize(
    "units,lost,p95,passed",
    [
        (45_000, 2, 300.0, True),
        (45_000, 3, 100.0, False),
        (45_000, 0, 300.1, False),
        (75_000, 0, 500.0, True),
        (75_000, 0, 500.1, False),
        (15_000, 0, 9_000.0, True),  # no latency limit at this size
    ],
)
def test_the_verdict_follows_the_limits(units: int, lost: int, p95: float, passed: bool) -> None:
    asked = [f"q{n}" for n in range(10)]
    small = _result(57, set(asked), 1.0)

    ok, line = scale_bench.verdict([small, _result(units, set(asked[lost:]), p95)])

    assert ok is passed
    assert line.startswith("Verdict: PASS" if passed else "Verdict: FAIL")


@pytest.mark.unit
def test_a_verdict_says_which_latency_limits_were_not_measured() -> None:
    ok, line = scale_bench.verdict([_result(57, {"q1"}, 1.0), _result(200, {"q1"}, 1.0)])

    assert ok
    assert "45000" in line
    assert "75000" in line
    assert "not measured" in line


@pytest.mark.unit
@pytest.mark.parametrize("where", ["data", "data/bench", "."])
def test_the_bench_refuses_the_real_database(where: str) -> None:
    database = scale_bench.REPO_ROOT / where / "scale.db"

    with pytest.raises(scale_bench.ScaleBenchError):
        scale_bench.refuse_database(database, Path("elsewhere") / "omnibot.db")


@pytest.mark.unit
def test_the_bench_refuses_the_configured_database(tmp_path: Path) -> None:
    with pytest.raises(scale_bench.ScaleBenchError):
        scale_bench.refuse_database(tmp_path / "scale.db", tmp_path / "scale.db")

    scale_bench.refuse_database(tmp_path / "scale.db", tmp_path / "omnibot.db")


@pytest.mark.integration
async def test_a_refused_run_opens_nothing(
    household: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "brain_db_path", household / "scale.db")

    with pytest.raises(scale_bench.ScaleBenchError):
        await scale_bench.run_scale(
            household, sizes=[100], sentences=5, repeats=1, client=httpx.AsyncClient()
        )

    assert not (household / "scale.db").exists()


async def _rows(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Everything the recall index holds, read through the product's connection."""
    queries = {
        "units": "SELECT * FROM recall_units ORDER BY id",
        "records": "SELECT * FROM conversation_records ORDER BY id",
        "vectors": "SELECT rowid, owner_entity_id, sensitivity, embedding "
        "FROM recall_units_vec ORDER BY rowid",
        "words": "SELECT rowid FROM recall_units_fts WHERE recall_units_fts MATCH 'apunte' "
        "ORDER BY rowid",
    }
    rows: dict[str, list[tuple[Any, ...]]] = {}
    for name, query in queries.items():
        cursor = await db.get_conn().execute(query)
        rows[name] = [tuple(row) for row in await cursor.fetchall()]
        await cursor.close()
    return rows


async def _open(path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(settings, "brain_db_path", path)
    await db.open_db()
    await db.run_migrations()
    return await upsert_entity(name="Canario Bench", type="person")


async def _the_product_way(owner: int, units: list[scale_bench.FillerUnit]) -> None:
    """The same units through ``insert_turn_unit`` and ``store_vector``, one by one."""
    base = _base_vectors(50)
    vectors = scale_bench.noisy(base[[unit.sentence for unit in units]], np.random.default_rng(3))
    for start in range(0, len(units), scale_bench.TURNS_PER_RECORD):
        group = units[start : start + scale_bench.TURNS_PER_RECORD]
        stored: list[int] = []
        async with db.transaction() as conn:
            record = await scale_bench.insert_record(conn, owner, group)
            for unit in group:
                turn = RecordedTurn(
                    at=unit.said_at,
                    heard=unit.body,
                    said="ok",
                    voice=TurnVerdict.VERIFIED,
                    correlation_id=unit.correlation_id,
                )
                stored.append(
                    await recall_store.insert_turn_unit(
                        conn, record_id=record, owner_entity_id=owner, turn=turn
                    )
                )
        for offset, unit_id in enumerate(stored):
            await recall_store.store_vector(
                unit_id, vectors[start + offset].tolist(), model=settings.embedding_model
            )


@pytest.mark.integration
async def test_the_bulk_rows_are_the_products_rows(
    household: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    units = _units(60)
    try:
        owner = await _open(household / "bulk.db", monkeypatch)
        await scale_bench.load_filler(
            owner, units, _base_vectors(50), np.random.default_rng(3), batch=16
        )
        bulk = await _rows(household / "bulk.db")
        health = await recall_store.index_health(db.get_conn())
        await db.close_db()

        owner = await _open(household / "product.db", monkeypatch)
        await _the_product_way(owner, units)
        product = await _rows(household / "product.db")
    finally:
        await db.close_db()

    assert bulk == product
    assert len(bulk["units"]) == len(bulk["vectors"]) == 60
    assert bulk["words"]
    assert health == recall_store.RecallIndexHealth(0, 0, 0, 0, 0)


@pytest.mark.unit
def test_the_noise_keeps_a_copy_close_to_its_sentence() -> None:
    base = _base_vectors(20)

    copies = scale_bench.noisy(base, np.random.default_rng(1))

    cosines = (copies * base).sum(axis=1)
    assert np.allclose(np.linalg.norm(copies, axis=1), 1.0, atol=1e-5)
    assert float(cosines.min()) > 0.99
    assert float(cosines.max()) < 1.0


def _embedder(request: httpx.Request) -> httpx.Response:
    text = json.loads(request.content)["input"]
    return httpx.Response(200, json={"embeddings": [_embedding(text)]})


@pytest.fixture
async def embedder() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_embedder)) as client:
        yield client


@pytest.mark.integration
async def test_a_small_run_measures_every_size(
    household: Path, embedder: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def provenance(_models: object) -> dict[str, object]:
        return {"code_commit": "abc"}

    monkeypatch.setattr(scale_bench, "gather_provenance", provenance)
    occurred: list[bool] = []
    searched = recall_bench.search_recall

    async def spy(*args: Any, **kwargs: Any) -> object:
        occurred.append(recall_store.occurred_time_on())
        return await searched(*args, **kwargs)

    tallied = scale_bench.tally
    calls: list[int] = []

    def lose_w1(*args: Any) -> tuple[set[str], int]:
        found, intruders = tallied(*args)
        calls.append(1)
        return (found | {"w1"} if len(calls) == 1 else found - {"w1"}), intruders

    monkeypatch.setattr(recall_bench, "search_recall", spy)
    monkeypatch.setattr(scale_bench, "tally", lose_w1)
    folder = household / "run"
    folder.mkdir()

    record = await scale_bench.run_scale(
        folder, sizes=[120, 200], sentences=10, repeats=1, client=embedder
    )

    assert [size.units for size in record.sizes] == [57, 120, 200]
    assert all(size.file_mb > 0 and size.backup_s > 0 for size in record.sizes)
    assert all(size.p95_ms >= size.p50_ms > 0 for size in record.sizes)
    # The fake embeddings are near nothing: only the questions asked by words alone find theirs.
    assert {"l1", "l2", "l3", "l4"} <= record.sizes[0].found
    assert not (folder / "backup").exists()
    assert record.stopped is None
    # The delivered robot reads the occurred time: every search of the run did.
    assert occurred
    assert all(occurred)
    assert all(size.cold_ms > 0 and size.ordinary_p95_ms > 0 for size in record.sizes)
    # Sizes above the base hold filler, which is where the ordinary words are.
    assert all(size.ordinary_word_units > 0 for size in record.sizes[1:])
    lost = record.sizes[2].lost
    assert [one.question for one in lost] == ["w1"]
    assert lost[0].places == 20
    assert 0 < lost[0].sentences <= 20

    report = scale_bench.render(record)
    assert "Verdict: " in report
    assert "without restic" in report
    assert "occurred time on" in report
    assert "copies of each sentence: 6 at 120, 14 at 200 units" in report
    assert "does not grow with the years" in report
    assert "lost w1" in report
    assert "different sentences" in report
    assert "words alone" in report
    assert str(household) not in report
    assert "Canario" not in report


@pytest.mark.unit
@pytest.mark.parametrize("sizes", [[57], [10, 200], []])
def test_a_size_must_be_above_the_small_base(sizes: list[int]) -> None:
    with pytest.raises(scale_bench.ScaleBenchError):
        scale_bench.checked_sizes(sizes, base=57)


@pytest.mark.unit
def test_an_existing_report_is_never_overwritten(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text("first", encoding="utf-8")

    assert scale_bench.main(["--out", str(report)]) == 2
    with pytest.raises(FileExistsError):
        scale_bench.write_report(report, "second")
    assert report.read_text(encoding="utf-8") == "first"


@pytest.mark.unit
def test_a_report_is_written_with_unix_newlines(tmp_path: Path) -> None:
    report = tmp_path / "new" / "report.md"

    scale_bench.write_report(report, "one\ntwo\n")

    assert report.read_bytes() == b"one\ntwo\n"


@pytest.mark.unit
def test_two_units_never_share_a_correlation_id() -> None:
    units = _units(200)

    assert len({unit.correlation_id for unit in units} | {uuid4()}) == 201


@pytest.mark.unit
def test_the_ordinary_questions_are_recall_questions_about_words_of_the_filler() -> None:
    said = {
        word
        for index in range(50)  # the first actions: even a small run holds their words
        for word in normalize_spanish(
            scale_bench.sentence_text(index, name="Zurando", number=41)
        ).split()
    }
    questions = scale_bench.ordinary_questions()

    assert len(questions) == 12
    for question in questions:
        cue = classify_recall_cue(question.raw, today=TODAY)
        assert cue is not None, question.raw
        words = content_words(cue.query)
        assert words, question.raw
        assert set(words) & said, question.raw
        assert not question.vector_off


@pytest.mark.unit
def test_the_p95_limit_is_judged_on_the_ordinary_questions_too() -> None:
    small = _result(57, {"q1"}, 1.0)

    ok, line = scale_bench.verdict([small, _result(45_000, {"q1"}, 100.0, ordinary_p95=300.1)])

    assert not ok
    assert "ordinary" in line


@pytest.mark.unit
async def test_only_searches_that_embed_are_timed() -> None:
    questions = recall_bench.load_bench(scale_bench.FIXTURE).questions

    class Runner:
        async def ask(self, question: Any, _gate: None) -> tuple[list[str], float]:
            return [question.id], 1000.0 if question.vector_off else 1.0

    hits, latencies = await scale_bench.ask_all(
        cast("recall_bench._Runner", Runner()), questions, repeats=2
    )

    assert set(hits) == {q.id for q in questions}
    assert set(latencies) == {1.0}
    assert len(latencies) == 2 * sum(not q.vector_off for q in questions)


@pytest.mark.unit
def test_the_spread_of_the_nearest_places_counts_different_sentences() -> None:
    assert scale_bench.spread([1, 2, 3, 4, 99], {1: 7, 2: 7, 3: 8, 4: 7}) == (5, 4, 3)


@pytest.mark.integration
@pytest.mark.parametrize("failing", ["sentences", "questions"])
async def test_a_failed_embedding_keeps_what_was_measured(
    failing: str, household: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def provenance(_models: object) -> dict[str, object]:
        return {}

    monkeypatch.setattr(scale_bench, "gather_provenance", provenance)
    written: list[int] = []
    load = scale_bench.load_filler

    async def loading(*args: Any, **kwargs: Any) -> object:
        written.append(1)
        return await load(*args, **kwargs)

    monkeypatch.setattr(scale_bench, "load_filler", loading)

    def handle(request: httpx.Request) -> httpx.Response:
        sentence = "apunté el" in json.loads(request.content)["input"]
        if (failing == "sentences" and sentence) or (failing == "questions" and written):
            raise httpx.ConnectError("gone", request=request)
        return _embedder(request)

    folder = household / "run"
    folder.mkdir()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        record = await scale_bench.run_scale(
            folder, sizes=[120, 200], sentences=10, repeats=1, client=client
        )

    assert [size.units for size in record.sizes] == [57]
    assert record.stopped == ("ConnectError" if failing == "sentences" else "BenchError")
    report = scale_bench.render(record)
    assert "INCOMPLETE" in report
    assert "Verdict: PASS" not in report


@pytest.mark.unit
@pytest.mark.parametrize("measured", [1, 0])
def test_an_incomplete_run_exits_2_and_writes_only_what_was_measured(
    measured: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stopped(*_args: object) -> scale_bench.ScaleRecord:
        return scale_bench.ScaleRecord(
            sizes=(_result(57, {"q1"}, 1.0),) * measured,
            questions=48,
            sentences=10,
            repeats=1,
            provenance={},
            stopped="ConnectError",
        )

    monkeypatch.setattr(scale_bench, "_run", stopped)
    report = tmp_path / "report.md"

    assert scale_bench.main(["--out", str(report)]) == 2
    assert report.exists() is bool(measured)
