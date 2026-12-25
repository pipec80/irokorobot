"""Years of memory: what recall, the database file and a backup cost as they grow (Plan 0097).

The 57 units and 48 questions of the recall bench, measured alone (the small base) and again after
invented ordinary turns take the database to 15,000, 45,000 and 75,000 units: 1, 3 and 5 years at
about 40 a day. A second set of 12 ordinary questions, about words the filler does use, is timed
beside them. The filler's vectors are 2,000 invented sentences embedded once by the configured
model and reused with a small seeded noise; their words vary a number and a name, so the word
index grows too. Everything lives in a temporary folder: the real database is never opened.

The units are written through the product's ``insert_turn_unit`` (its classification, its word
index triggers), a thousand per transaction; only the vector's row is written here, in bulk.

Ollama must be up. Never run it while Pipec rehearses, nor beside the gate. Usage:
    just scale-bench
    just scale-bench --sizes 200 400 --sentences 50 --out small.md
"""

from __future__ import annotations

from pathlib import Path
import sys

# Direct execution (just scale-bench) puts scripts/ on sys.path[0]; the server imports below
# need the repo root (pytest adds it via pyproject).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # after the sys.path bootstrap, by design
import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import itertools
import logging
import random
import shutil
import sqlite3
import statistics
import tempfile
from time import perf_counter
from typing import TYPE_CHECKING, Final
from uuid import UUID

import httpx
import numpy as np
from server.backup.snapshot import stage_snapshot
from server.cognition.recall_cues import CueStrength, classify_recall_cue, content_words
from server.exceptions import BackupError, BrainMemoryError, LLMError
from server.llm_transport import ollama_embed
from server.memory import recall_index, recall_store
from server.memory.conversation_types import RecordedTurn, TurnVerdict
from server.memory.embeddings import EMBEDDING_DIM
from server.memory.household_time import household_zone
from server.memory.recall_search import RECALL_MAX_TERMS, RECALL_VECTOR_K
from server.memory.retrieval import match_expression
from server.settings import settings
from server.timestamps import instant_text

from scripts import recall_bench
from scripts.document_bench import gather_provenance, percentile
from scripts.harness_protocol import REPO_ROOT, folder_refusal
from server import db

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import aiosqlite

logger = logging.getLogger(__name__)

FIXTURE: Final = REPO_ROOT / "tests" / "evals" / "recall_bench_v1.yaml"
DEFAULT_OUT: Final = Path("docs/evals/0097-scale-bench.md")
#: 1, 3 and 5 years of units.
SIZES: Final = (15_000, 45_000, 75_000)
SENTENCES_TOTAL: Final = 2_000
PER_DAY: Final = 40
TURNS_PER_RECORD: Final = 8
SEED: Final = 97
#: The length of the noise added to a sentence's unit vector before it is scaled back to 1.
NOISE: Final = 0.05
#: The limits of the plan: p95 of ``search_recall`` by size, and the questions a size may lose.
P95_LIMITS_MS: Final[dict[int, float]] = {45_000: 300.0, 75_000: 500.0}
MAX_LOST: Final = 2
#: Times every question is asked at each size, for the percentiles.
REPEATS: Final = 3
#: Ordinary questions about the filler's first actions, so their words are in thousands of units:
#: every word hit outside the nearest places costs a distance, which the bench's own questions,
#: whose words the filler does not use, hardly ever pay. Timed only; never found or lost.
_ORDINARY: Final = (
    "¿Qué te conté de las plantas?", "¿Qué te conté de la bodega?",
    "¿Qué te conté de la reja?", "¿Qué te dije del auto?",
    "¿Qué te conté del lavaplatos?", "¿Qué te conté de la sopa de verduras?",
    "¿Qué te conté del pasto?", "¿Qué te conté de la vereda?",
    "¿Qué te conté de los tornillos?", "¿Qué te conté de los libros?",
    "¿Qué te conté de las bisagras?", "¿Qué te conté del botón?",
)  # fmt: skip
#: What a hit on a filler unit is called: no question expects it.
FILLER: Final = "filler"
_BATCH: Final = 1_000
_PROGRESS_EVERY: Final = 200
_DATABASE: Final = "scale.db"
_NEVER: Final = "2099-01-01T00:00:00.000000+00:00"
_FIRST_HOUR: Final = 8
_MINUTES_APART: Final = 18
_MB: Final = 1_000_000

# Invented, ordinary and never sensitive: 50 x 10 x 4 = 2,000 different sentences.
_ACTIONS: Final = (
    "Regué las plantas", "Ordené la bodega", "Pinté la reja", "Lavé el auto",
    "Arreglé el lavaplatos", "Preparé una sopa de verduras", "Corté el pasto", "Barrí la vereda",
    "Compré tornillos", "Devolví unos libros", "Aceité las bisagras", "Cosí un botón",
    "Armé una repisa", "Limpié los vidrios", "Colgué la ropa", "Busqué un martillo",
    "Caminé un buen rato", "Anduve en micro", "Anoté las compras", "Cociné un arroz",
    "Horneé unas galletas", "Cambié una ampolleta", "Separé el reciclaje", "Sumé unas boletas",
    "Planché las camisas", "Moví el escritorio", "Dibujé un plano", "Escuché la radio",
    "Leí unas páginas", "Tomé un café", "Ensayé un acorde", "Jugué a las cartas",
    "Saqué la basura", "Saqué unas fotocopias", "Pegué una taza", "Afilé los cuchillos",
    "Desarmé un ventilador", "Llené las botellas", "Hice una fila larga", "Esperé una encomienda",
    "Cambié las sábanas", "Sembré cilantro", "Podé el limonero", "Guardé las herramientas",
    "Probé un aliño nuevo", "Cargué la linterna", "Actualicé el computador", "Tendí la cama",
    "Ordené unas fotos", "Inflé las ruedas",
)  # fmt: skip
_MOMENTS: Final = (
    "temprano en la mañana", "antes de almorzar", "después del almuerzo", "a media tarde",
    "al caer el sol", "ya de noche", "cuando aclaró", "mientras lloviznaba",
    "con harto calor", "en un rato libre",
)  # fmt: skip
_PLACES: Final = ("en la casa", "en el patio", "en el taller", "cerca de la plaza")
_NAME_PARTS: Final = (
    ("Zu", "Ka", "Mo", "Ri", "Te", "Lu", "Na", "Vo", "Pe", "Di", "So", "Gu"),
    ("rale", "mino", "tasu", "belo", "quira", "dofe", "lumi", "zane"),
    ("ndo", "rio", "nia", "lda", "mir", "ces", "vel", "ton"),
)
#: Invented names, none of them a word of the bench: 768 different ones for the word index.
NAMES: Final = tuple("".join(parts) for parts in itertools.product(*_NAME_PARTS))


class ScaleBenchError(RuntimeError):
    """The bench cannot run as asked."""


@dataclass(frozen=True)
class FillerUnit:
    """One invented turn: which sentence it repeats, its words and when it was told."""

    sentence: int
    body: str
    said_at: datetime
    correlation_id: UUID


@dataclass(frozen=True)
class LostQuestion:
    """A question found at the small base and not at a size: what its nearest places held.

    Attributes:
        question: Its id.
        places: Nearest places the vector search filled; 0 for a question of words alone.
        filler: Places held by filler units.
        sentences: Different sentences among them; each unit of the bench counts as its own.
    """

    question: str
    places: int
    filler: int
    sentences: int


@dataclass(frozen=True)
class SizeResult:
    """What one size measured.

    Attributes:
        units: Recall units in the database.
        found: Ids of the questions answered right: every expected unit among the hits, or no
            hit when none is expected.
        intruders: Questions with a hit they did not expect.
        p50_ms: Median of ``search_recall`` over the bench's questions that embed.
        p95_ms: Its 95th percentile.
        file_mb: The database file after a checkpoint, in MB.
        backup_s: Seconds the product's snapshot took.
        cold_ms: The first search after the database is reopened.
        ordinary_p50_ms: Median of ``search_recall`` over the ordinary questions.
        ordinary_p95_ms: Its 95th percentile.
        bench_word_units: Median units a bench question's words name.
        ordinary_word_units: Median units an ordinary question's words name.
        lost: The questions of the small base not found here.
    """

    units: int
    found: frozenset[str]
    intruders: int
    p50_ms: float
    p95_ms: float
    file_mb: float
    backup_s: float
    cold_ms: float
    ordinary_p50_ms: float
    ordinary_p95_ms: float
    bench_word_units: int
    ordinary_word_units: int
    lost: tuple[LostQuestion, ...]


@dataclass(frozen=True)
class ScaleRecord:
    """One run, the small base first; ``stopped`` names the error that left it incomplete."""

    sizes: tuple[SizeResult, ...]
    questions: int
    sentences: int
    repeats: int
    provenance: Mapping[str, object]
    stopped: str | None = None


def sentence_text(index: int, *, name: str, number: int) -> str:
    """The invented sentence *index* (0 to 1,999) with its name and number."""
    action = _ACTIONS[index % len(_ACTIONS)]
    moment = _MOMENTS[index // len(_ACTIONS) % len(_MOMENTS)]
    place = _PLACES[index // (len(_ACTIONS) * len(_MOMENTS)) % len(_PLACES)]
    return f"{action} {moment} {place} con {name} y apunté el {number}."


def filler_units(count: int, *, seed: int, sentences: int, today: date) -> list[FillerUnit]:
    """*count* invented turns, the newest yesterday, ``PER_DAY`` a day going back.

    The same seed gives the same units, and a shorter list is the start of a longer one.
    """
    rng = random.Random(seed)  # noqa: S311 - invented filler, not a secret
    units: list[FillerUnit] = []
    for position in range(count):
        days_ago, slot = divmod(position, PER_DAY)
        told = datetime.combine(
            today - timedelta(days=days_ago + 1), time(_FIRST_HOUR), tzinfo=household_zone()
        )
        sentence = rng.randrange(sentences)
        name, number = rng.choice(NAMES), rng.randrange(1, 100_000)
        units.append(
            FillerUnit(
                sentence=sentence,
                body=sentence_text(sentence, name=name, number=number),
                said_at=told + timedelta(minutes=slot * _MINUTES_APART),
                correlation_id=UUID(int=rng.getrandbits(128), version=4),
            )
        )
    return units


def noisy(vectors: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Unit vectors a little away from *vectors* (one per row), as float32."""
    noise = rng.standard_normal(vectors.shape) * (NOISE / np.sqrt(vectors.shape[1]))
    moved = vectors + noise
    unit: np.ndarray = (moved / np.linalg.norm(moved, axis=1, keepdims=True)).astype(np.float32)
    return unit


def refuse_database(database: Path, configured: Path) -> None:
    """Refuse the household's database. Nothing is opened.

    Args:
        database: The database the bench would create.
        configured: The configured ``BRAIN_DB_PATH``.

    Raises:
        ScaleBenchError: If it is under the repository's ``data/``, in the repository's root or
            the configured database.
    """
    reason = folder_refusal(database.parent, database)
    if reason is None and database.resolve() == configured.resolve():
        reason = "it is the configured database"
    if reason is not None:
        raise ScaleBenchError(f"the bench does not open that database: {reason}")


def checked_sizes(sizes: Sequence[int], *, base: int) -> list[int]:
    """The sizes in growing order, each above the small base.

    Raises:
        ScaleBenchError: If there is none or one is not above *base*.
    """
    ordered = sorted(set(sizes))
    if not ordered or ordered[0] <= base:
        raise ScaleBenchError(f"every size must be above the {base} units of the small base")
    return ordered


async def insert_record(conn: aiosqlite.Connection, owner: int, group: Sequence[FillerUnit]) -> int:
    """Write the closed conversation record that holds *group*, inside the caller's transaction."""
    first, last = (
        instant_text(min(unit.said_at for unit in group)),
        instant_text(max(unit.said_at for unit in group)),
    )
    cursor = await conn.execute(
        "INSERT INTO conversation_records (owner_entity_id, started_at, last_turn_at, "
        "closed_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (owner, first, last, last, _NEVER),
    )
    record_id = int(cursor.lastrowid or 0)
    await cursor.close()
    return record_id


async def _insert_group(
    conn: aiosqlite.Connection, owner: int, group: Sequence[FillerUnit]
) -> list[int]:
    record_id = await insert_record(conn, owner, group)
    ids: list[int] = []
    for unit in group:
        turn = RecordedTurn(
            at=unit.said_at,
            heard=unit.body,
            said="ok",
            voice=TurnVerdict.VERIFIED,
            correlation_id=unit.correlation_id,
        )
        ids.append(
            await recall_store.insert_turn_unit(
                conn, record_id=record_id, owner_entity_id=owner, turn=turn
            )
        )
    return ids


async def load_filler(
    owner: int,
    units: Sequence[FillerUnit],
    base: np.ndarray,
    rng: np.random.Generator,
    *,
    batch: int = _BATCH,
) -> dict[int, int]:
    """Write *units* with their vectors into the open database, one transaction per batch.

    Args:
        owner: The owner of every unit.
        units: The invented turns.
        base: One vector per sentence, by sentence index.
        rng: The noise's generator.
        batch: Units per transaction.

    Returns:
        The sentence of each written unit, by unit id.
    """
    done = 0
    said: dict[int, int] = {}
    for chunk in itertools.batched(units, batch):
        vectors = noisy(base[[unit.sentence for unit in chunk]], rng)
        async with db.transaction() as conn:
            ids: list[int] = []
            for group in itertools.batched(chunk, TURNS_PER_RECORD):
                ids += await _insert_group(conn, owner, group)
            # The row `recall_store.store_vector` writes, for a unit that has no vector yet.
            await conn.executemany(
                "INSERT INTO recall_units_vec (rowid, owner_entity_id, sensitivity, embedding) "
                "SELECT id, owner_entity_id, sensitivity, ? FROM recall_units WHERE id = ?",
                [(vector.tobytes(), unit_id) for vector, unit_id in zip(vectors, ids, strict=True)],
            )
            await conn.executemany(
                "UPDATE recall_units SET embedding_model = ? WHERE id = ?",
                [(settings.embedding_model, unit_id) for unit_id in ids],
            )
        said.update(zip(ids, (unit.sentence for unit in chunk), strict=True))
        done += len(chunk)
        if done % (batch * 10) == 0 or done == len(units):
            logger.info("  written %d/%d units", done, len(units))
    return said


async def _embed_sentences(client: httpx.AsyncClient, count: int) -> np.ndarray:
    """Embed the invented sentences once, with the product's own function; kept in memory only."""
    vectors = np.empty((count, EMBEDDING_DIM), dtype=np.float32)
    for index in range(count):
        text = sentence_text(index, name=NAMES[index % len(NAMES)], number=index + 1)
        vectors[index] = await ollama_embed(
            client, text, model=settings.embedding_model, timeout=settings.ollama_timeout_s
        )
        if (index + 1) % _PROGRESS_EVERY == 0 or index + 1 == count:
            logger.info("  embedded %d/%d sentences", index + 1, count)
    return vectors


def tally(
    questions: Sequence[recall_bench.BenchQuestion], hits: Mapping[str, Sequence[str]]
) -> tuple[set[str], int]:
    """Which questions were answered right, and how many got a unit they did not expect."""
    found: set[str] = set()
    intruders = 0
    for question in questions:
        got = set(hits[question.id])
        answered = question.expected <= got if question.expected else not got
        if answered:
            found.add(question.id)
        intruders += bool(got - question.expected)
    return found, intruders


def percentiles(latencies: Sequence[float]) -> tuple[float, float]:
    """p50 and p95, nearest rank, as the other benches compute them."""
    return percentile(latencies, 0.5), percentile(latencies, 0.95)


def ordinary_questions() -> list[recall_bench.BenchQuestion]:
    """The 12 ordinary questions, in the bench's own shape; they expect nothing."""
    return [
        recall_bench.BenchQuestion(
            id=f"o{number}",
            klass="ordinary",
            half="check",
            raw=raw,
            strength=CueStrength.STRONG,
            expected=frozenset(),
            vector_off=False,
            capitalized_common_noun=False,
        )
        for number, raw in enumerate(_ORDINARY, start=1)
    ]


async def ask_all(
    runner: recall_bench._Runner,
    questions: Sequence[recall_bench.BenchQuestion],
    repeats: int,
) -> tuple[dict[str, list[str]], list[float]]:
    """Every question through the production gate, *repeats* times.

    Returns:
        The hits of each question and the milliseconds of the searches that embed: a question of
        words alone never reaches the model, so it is not timed.
    """
    hits: dict[str, list[str]] = {}
    latencies: list[float] = []
    for _ in range(repeats):
        for question in questions:
            hits[question.id], elapsed_ms = await runner.ask(question, None)
            if not question.vector_off:
                latencies.append(elapsed_ms)
    return hits, latencies


def spread(nearest: Sequence[int], sentence_of: Mapping[int, int]) -> tuple[int, int, int]:
    """What the nearest places of one question held.

    Args:
        nearest: The unit ids of the places.
        sentence_of: The sentence of every filler unit; any other unit is one of the bench's.

    Returns:
        The places, those held by filler and the different sentences among them all.
    """
    filler = sum(unit in sentence_of for unit in nearest)
    different = {
        ("filler", sentence_of[unit]) if unit in sentence_of else ("bench", unit)
        for unit in nearest
    }
    return len(nearest), filler, len(different)


async def _lost_question(
    runner: recall_bench._Runner,
    question: recall_bench.BenchQuestion,
    sentence_of: Mapping[int, int],
) -> LostQuestion:
    cue = classify_recall_cue(question.raw, today=runner.bench.today)
    if cue is None or question.vector_off:
        return LostQuestion(question.id, 0, 0, 0)
    vector = await ollama_embed(
        runner.online, cue.query, model=settings.embedding_model, timeout=settings.ollama_timeout_s
    )
    # The KNN's own places: the search applies a question's window only after them.
    nearest = await recall_store.vector_hits(
        owner_entity_id=runner.loaded.owner,
        vector=vector,
        since=None,
        until=None,
        now=instant_text(datetime.now(UTC)),
        k=RECALL_VECTOR_K,
    )
    return LostQuestion(question.id, *spread([unit for unit, _ in nearest], sentence_of))


async def _word_units(
    runner: recall_bench._Runner, questions: Sequence[recall_bench.BenchQuestion]
) -> int:
    """The median number of units the words of one of *questions* name, as the search reads them."""
    counts: list[int] = []
    for question in questions:
        cue = classify_recall_cue(question.raw, today=runner.bench.today)
        terms = [] if cue is None else content_words(cue.query)[:RECALL_MAX_TERMS]
        if terms:
            cursor = await db.get_conn().execute(
                "SELECT COUNT(*) FROM recall_units_fts WHERE recall_units_fts MATCH ?",
                (match_expression(terms),),
            )
            row = await cursor.fetchone()
            await cursor.close()
            counts.append(0 if row is None else int(row[0]))
    return int(statistics.median(counts)) if counts else 0


async def _backup_seconds(folder: Path) -> float:
    """Time the product's own snapshot (no restic, no password) and remove it."""
    staging = folder / "backup"
    started = perf_counter()
    await stage_snapshot(staging, now=datetime.now(UTC))
    elapsed = perf_counter() - started
    shutil.rmtree(staging)
    return elapsed


async def _measure(
    runner: recall_bench._Runner,
    folder: Path,
    repeats: int,
    *,
    sentence_of: Mapping[int, int],
    base: frozenset[str] | None,
) -> SizeResult:
    """Measure the database as it is; *base* is what the small base found."""
    units = await recall_store.count_rows(db.get_conn(), "SELECT COUNT(*) FROM recall_units")
    questions = runner.bench.questions
    await db.close_db()  # SQLite's own cache starts empty for the cold search
    await db.open_db()
    _, cold_ms = await runner.ask(next(q for q in questions if not q.vector_off), None)
    hits, latencies = await ask_all(runner, questions, repeats)
    found, intruders = tally(questions, hits)
    ordinary = ordinary_questions()
    _, ordinary_latencies = await ask_all(runner, ordinary, repeats)
    lost = [
        await _lost_question(runner, question, sentence_of)
        for question in questions
        if base is not None and question.id in base - found
    ]
    await db.checkpoint_wal()
    file_mb = settings.brain_db_path.stat().st_size / _MB
    p50, p95 = percentiles(latencies)
    ordinary_p50, ordinary_p95 = percentiles(ordinary_latencies)
    result = SizeResult(
        units=units,
        found=frozenset(found),
        intruders=intruders,
        p50_ms=p50,
        p95_ms=p95,
        file_mb=file_mb,
        backup_s=await _backup_seconds(folder),
        cold_ms=round(cold_ms, 1),
        ordinary_p50_ms=ordinary_p50,
        ordinary_p95_ms=ordinary_p95,
        bench_word_units=await _word_units(runner, questions),
        ordinary_word_units=await _word_units(runner, ordinary),
        lost=tuple(lost),
    )
    logger.info("%s", _row(result, len(questions), lost=None))
    logger.info("%s", _latency_row(result))
    return result


async def _grow_and_measure(
    bench: recall_bench.Bench,
    folder: Path,
    *,
    sizes: Sequence[int],
    sentences: int,
    repeats: int,
    client: httpx.AsyncClient,
    results: list[SizeResult],
) -> None:
    """Add each size's measurement to *results* as it is made, so a failure keeps them."""
    loaded = await recall_bench._load(bench, client)
    await recall_index.warm_up(client)
    # A hit on a unit the bench did not write is a filler unit.
    names: defaultdict[int, str] = defaultdict(lambda: FILLER, loaded.bench_ids)
    loaded = recall_bench._Loaded(owner=loaded.owner, bench_ids=names)
    async with httpx.AsyncClient(transport=httpx.MockTransport(recall_bench._refuse)) as offline:
        runner = recall_bench._Runner(bench, loaded, client, offline)
        results.append(await _measure(runner, folder, repeats, sentence_of={}, base=None))
        base = await _embed_sentences(client, sentences)
        units = filler_units(
            sizes[-1] - len(bench.units), seed=SEED, sentences=sentences, today=bench.today
        )
        rng = np.random.default_rng(SEED)
        sentence_of: dict[int, int] = {}
        written = 0
        for size in sizes:
            target = size - len(bench.units)
            sentence_of |= await load_filler(loaded.owner, units[written:target], base, rng)
            written = target
            results.append(
                await _measure(
                    runner, folder, repeats, sentence_of=sentence_of, base=results[0].found
                )
            )


async def run_scale(
    folder: Path,
    *,
    sizes: Sequence[int],
    sentences: int,
    repeats: int,
    client: httpx.AsyncClient,
) -> ScaleRecord:
    """Run the bench in *folder*, on a database of its own.

    Args:
        folder: An empty temporary folder.
        sizes: Units to measure at, above the small base.
        sentences: Invented sentences to embed (1 to 2,000).
        repeats: Times each question is asked at each size.
        client: The HTTP client of the embedding model.

    Returns:
        The record, the small base first; after a failure of the model, the database or a backup,
        what had been measured, with ``stopped`` set.

    Raises:
        ScaleBenchError: If the folder would put the database on the household's, or a size is
            not above the small base.
    """
    database = folder / _DATABASE
    refuse_database(database, settings.brain_db_path)
    bench = recall_bench.load_bench(FIXTURE)
    ordered = checked_sizes(sizes, base=len(bench.units))
    settings.brain_db_path = database
    settings.documents_dir = folder / "documents"  # the snapshot looks there
    # As the delivered robot searches: the occurred time on, so a window reads when it happened.
    settings.memory_enabled = True
    settings.recall_enabled = True
    settings.occurred_time_enabled = True
    results: list[SizeResult] = []
    stopped: str | None = None
    await db.open_db()
    try:
        await db.run_migrations()
        ran = await gather_provenance((settings.embedding_model,))
        try:
            await _grow_and_measure(
                bench,
                folder,
                sizes=ordered,
                sentences=sentences,
                repeats=repeats,
                client=client,
                results=results,
            )
        except (
            httpx.HTTPError,
            LLMError,
            BrainMemoryError,
            recall_bench.BenchError,
            BackupError,
            sqlite3.Error,
            OSError,
        ) as exc:
            stopped = type(exc).__name__  # its message may name the temporary folder
    finally:
        await db.close_db()
    return ScaleRecord(
        sizes=tuple(results),
        questions=len(bench.questions),
        sentences=sentences,
        repeats=repeats,
        provenance=ran,
        stopped=stopped,
    )


def verdict(results: Sequence[SizeResult]) -> tuple[bool, str]:
    """Judge every size against the small base (the first result) and the latency limits.

    Returns:
        Whether no limit was passed over, and the report's verdict line.
    """
    small, *grown = results
    over: list[str] = []
    for result in grown:
        lost = len(small.found - result.found)
        if lost > MAX_LOST:
            over.append(f"{result.units} units lose {lost} questions (at most {MAX_LOST})")
        limit = P95_LIMITS_MS.get(result.units)
        if limit is None:
            continue
        for kind, p95 in (("bench", result.p95_ms), ("ordinary", result.ordinary_p95_ms)):
            if p95 > limit:
                over.append(
                    f"{result.units} units: p95 of the {kind} questions {p95} ms "
                    f"(at most {limit:.0f})"
                )
    measured = {result.units for result in grown}
    unmeasured = [str(size) for size in P95_LIMITS_MS if size not in measured]
    line = "Verdict: PASS" if not over else f"Verdict: FAIL: {'; '.join(over)}"
    if unmeasured:
        line += f" (p95 limit not measured at {', '.join(unmeasured)} units)"
    return not over, line


def _row(result: SizeResult, questions: int, *, lost: int | None) -> str:
    return (
        f"| {result.units} | {len(result.found)} of {questions} | "
        f"{'-' if lost is None else lost} | {result.intruders} | "
        f"{result.file_mb:.1f} | {result.backup_s:.1f} |"
    )


def _latency_row(result: SizeResult) -> str:
    return (
        f"| {result.units} | {result.cold_ms} | {result.p50_ms} | {result.p95_ms} | "
        f"{result.ordinary_p50_ms} | {result.ordinary_p95_ms} | {result.bench_word_units} | "
        f"{result.ordinary_word_units} |"
    )


def _lost_line(units: int, lost: LostQuestion) -> str:
    if not lost.places:
        return f"- {units} units, lost {lost.question}: it searches by words alone."
    return (
        f"- {units} units, lost {lost.question}: of its {lost.places} nearest places, "
        f"{lost.filler} held filler; {lost.sentences} different sentences among all of them."
    )


def _copies(record: ScaleRecord) -> str:
    small = record.sizes[0].units
    each = ", ".join(
        f"{(result.units - small) / record.sentences:.0f} at {result.units}"
        for result in record.sizes[1:]
    )
    copies = f"{each} units" if each else "no filler size was measured"
    return (
        f"- **Copies:** the filler repeats {record.sentences} sentences; copies of each sentence: "
        f"{copies}, against the {RECALL_VECTOR_K} nearest places a search takes "
        "(k). The number of different meanings does not grow with the years, only their copies; "
        "real years of talk would hold more meanings and fewer copies of each."
    )


def render(record: ScaleRecord) -> str:
    """The report: counts, times and sizes; no text of any unit and no path."""
    small = record.sizes[0]
    rows = [
        _row(result, record.questions, lost=len(small.found - result.found))
        for result in record.sizes
    ]
    lost = [_lost_line(result.units, one) for result in record.sizes for one in result.lost]
    ran = [f"- {key}: {value}" for key, value in record.provenance.items() if key != "d3_variant"]
    ok, line = verdict(record.sizes)
    if record.stopped is not None:
        line = (
            f"Verdict: INCOMPLETE: the run stopped ({record.stopped}); only the sizes below "
            f"were measured.{'' if ok else f' Already over a limit. {line}'}"
        )
    lines = [
        "# Scale bench: years of memory (Plan 0097 Task 14)",
        "",
        f"Run on {datetime.now(UTC):%Y-%m-%d %H:%M} UTC with `just scale-bench`, on a temporary "
        "database.",
        "",
        *ran,
        f"- embedding model: {settings.embedding_model}; gate: "
        f"{settings.recall_max_distance} (vector), {settings.recall_word_max_distance} (words); "
        "occurred time on, as the delivered robot searches",
        "",
        f"The small base is the {small.units} units of `recall_bench_v1.yaml`; the rest are "
        f"invented turns ({record.sentences} sentences embedded once, reused with seeded noise "
        f"{NOISE}, seed {SEED}), about {PER_DAY} a day.",
        "",
        line,
        "",
        "| Units | Found | Lost against the small base | Intruders | File MB | Backup s |",
        "|---|---|---|---|---|---|",
        *rows,
        "",
        "| Units | Cold first search ms | Bench p50 ms | Bench p95 ms | Ordinary p50 ms | "
        "Ordinary p95 ms | Units named by a bench question | Units named by an ordinary one |",
        "|---|---|---|---|---|---|---|---|",
        *(_latency_row(result) for result in record.sizes),
        "",
        *lost,
        *([""] if lost else []),
        _copies(record),
        f"- **Found:** of the {record.questions} questions, those with every expected unit among "
        "the three hits, and those that expect none and got none. The production gate.",
        "- **Lost:** questions found at the small base and not at this size.",
        "- **Intruders:** questions with at least one hit they did not expect.",
        f"- **p50 and p95:** `search_recall`, the question's embedding included, {record.repeats} "
        "times each question. The bench's questions that search by words alone are not timed. "
        "The p95 limits are judged on both sets.",
        f"- **Ordinary questions:** {len(_ORDINARY)} questions about words the filler does use; "
        "they are only timed. The last two columns are the word overlap: the median number of "
        "units a question's words name.",
        "- **Cold first search:** one search right after the database is reopened; the model is "
        "loaded and the system's file cache is warm.",
        "- **Backup:** the product's own snapshot (online copy, biometrics stripped, `VACUUM`, "
        "check) without restic and without a password: restic's own time is not in it.",
        "- **File:** the recall units with their records, word index and vectors. No raw turns, "
        "episodes, facts or documents.",
        "",
    ]
    return "\n".join(lines)


def write_report(path: Path, text: str) -> None:
    """Write a new report with ``\\n`` newlines.

    Raises:
        FileExistsError: If *path* exists: a report is never overwritten.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as report:
        report.write(text)


async def _run(sizes: Sequence[int], sentences: int, repeats: int) -> ScaleRecord:
    with tempfile.TemporaryDirectory(prefix="scale-bench-") as folder:
        async with httpx.AsyncClient() as client:
            return await run_scale(
                Path(folder), sizes=sizes, sentences=sentences, repeats=repeats, client=client
            )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the bench, print and write its report.

    Returns:
        0 when no limit was passed over, 1 when one was, 2 when the bench would not run or
        stopped before the end (what it measured is still written).
    """
    parser = argparse.ArgumentParser(description="Years of memory (Plan 0097 Task 14).")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    parser.add_argument(
        "--sentences",
        type=int,
        choices=range(1, SENTENCES_TOTAL + 1),
        metavar=f"1..{SENTENCES_TOTAL}",
        default=SENTENCES_TOTAL,
    )
    parser.add_argument("--repeats", type=int, default=REPEATS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per embedding otherwise
    # Its INFO names the database's path; its warnings repeat at every words-only question,
    # which the bench asks on purpose (an unexpected one stops the run in `ask`).
    logging.getLogger("server").setLevel(logging.ERROR)
    if args.out.exists():
        logger.error("the report exists and is never overwritten: give another --out")
        return 2
    try:
        record = asyncio.run(_run(args.sizes, args.sentences, max(1, args.repeats)))
    except ScaleBenchError as exc:
        logger.error("%s", exc)
        return 2
    if record.stopped is not None:
        logger.error("the bench stopped before the end: %s", record.stopped)
    if record.sizes:
        report = render(record)
        write_report(args.out, report)
        sys.stdout.write(report)
    if record.stopped is not None:
        return 2
    return 0 if verdict(record.sizes)[0] else 1


if __name__ == "__main__":
    raise SystemExit(main())
