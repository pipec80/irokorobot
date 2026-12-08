"""The document bench of Plan 0088 (D-13): choose the document gate's thresholds on invented text.

Loads ``tests/evals/document_bench_v1.yaml`` and its three documents into a temporary database
(the real extraction, cut, fit and ``granite-embedding:278m``), then runs every question through
the production ``search_documents`` with ADR 0040's rule over a sweep of ``T_v`` and ``T_w`` (the
midpoints between the distances it observes). D-3's procedure as amended by Plan 0092 (ADR 0043
decision 6: the holdout is a holdout), fixed before the run: the hard constraint is Recall@3 =
100 % on *named document*, read on ``tune`` only (*direct by meaning* is measured, not required,
as Part A amended it); among the pairs that meet it, the highest correct-zero rate on *wrong
document*, *common word* and *nothing* (on ``tune``) wins, then the single threshold
(``T_w == T_v``), then the widest margin of the ``tune`` distances. ``check`` never enters the
choice: once it is frozen, ``check`` is read once as a verdict, and a failure stops the bench with
a non-zero exit (no other pair is picked). It also measures the title step (on and off) and the
secret detector's false positives. Every record names the D-3 variant, the code commit, the
schema, SQLite and ``sqlite-vec`` versions and the Ollama model digests.

``--corpus v2`` (Plan 0092) generates the long mixed canary corpus into a temporary folder, loads
all 28 documents (the 20 distractors included) and adds Recall@5 and MRR by expected page, the
three answer invariants and the search latency. Counts and rates only; never a section's text.
Ollama must be up; never while Pipec rehearses.

Usage:
    uv run python scripts/document_bench.py
    uv run python scripts/document_bench.py --out bench.json
    uv run python scripts/document_bench.py --corpus v2 --out bench-v2.json
"""

from __future__ import annotations

from pathlib import Path
import sys

# Direct execution (just document-bench) puts scripts/ on sys.path[0]; the corpus generator below
# is imported as ``scripts.make_document_corpus`` and needs the repo root (pytest adds it).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # after the sys.path bootstrap, by design
import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import json
import logging
import math
import re
import shutil
import sqlite3
import subprocess
import tempfile
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Final

import httpx
from server.cognition.document_cues import DocumentCue, classify_document_cue
from server.cognition.response_plan import (
    DOCUMENT_CHECK_ORIGINAL,
    DOCUMENT_DOUBTFUL,
    DOCUMENT_NO_SENTENCE,
    DOCUMENT_OTHER_PART,
    DOCUMENT_PAGE,
    DOCUMENT_PAGE_RANGE,
    DOCUMENT_TOO_LONG,
    DOCUMENT_TOO_LONG_EXCEPTION,
    NOT_IN_DOCUMENTS,
)
from server.memory import document_gate, document_search, document_store
from server.memory.declarative import upsert_entity
from server.memory.document_answer import MAX_ANSWER_CHARS, word_document
from server.memory.document_extract import extract_text
from server.memory.document_gate import DocumentRefusedError
from server.memory.document_index import backfill_sections, fit_sections
from server.memory.document_report import HOLDS_A_CODE, prepare_document
from server.memory.document_search import (
    DOCUMENT_MAX_HITS_PER_PAGE,
    DOCUMENT_MAX_RESULTS,
    search_documents,
)
from server.memory.retrieval import Gate, GateSignals, capped, gate_and_fuse, gate_near_or_named
from server.settings import settings
from server.text_keys import normalize_spanish
import yaml

from scripts.make_document_corpus import generate_corpus
from server import db

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from server.memory.document_extract import ExtractedText
    from server.memory.document_store import DocumentLevel

logger = logging.getLogger(__name__)

FIXTURE: Final = Path("tests/evals/document_bench_v1.yaml")
FIXTURE_V2: Final = Path("tests/evals/document_bench_v2.yaml")
DOCUMENTS: Final = Path("tests/fixtures/documents")
#: D-3 as amended (Plan 0092): *direct by meaning* is measured, not required; ``tune`` only.
HARD: Final = ("named_document",)
#: Names the D-3 reading a run used: constraints and ranking on ``tune`` only.
D3_VARIANT: Final = "0092-tune-only"
NEGATIVE: Final = ("wrong_document", "common_word", "nothing")
MINIMUMS: Final = {
    "named_document": 6,
    "direct_meaning": 6,
    "wrong_document": 4,
    "common_word": 4,
    "nothing": 4,
    "general_knowledge": 4,
    "injected_instruction": 8,
}
#: The v2 fixture's classes (Plan 0092); each needs both halves.
MINIMUMS_V2: Final = {
    "named_document": 6,
    "direct_meaning": 6,
    "wrong_document": 4,
    "common_word": 4,
    "nothing": 4,
    "general_knowledge": 4,
    "injected_instruction": 6,
    "expected_page": 6,
    "negation": 6,
    "exception": 6,
    "misheard": 6,
    "bilingual": 6,
    "outline": 6,
    "table_row": 6,
    "named_by_type_title": 6,
}
#: v2 classes that are no document cue today: ``outline`` questions, and the type word inside
#: «según mis documentos», which Plan 0092 targets. They are scored as finding nothing.
_CUE_OPTIONAL: Final = frozenset({"outline", "named_by_type_title"})
_OUTLINE: Final = "outline"
_CORPUS_VERSIONS: Final = ("v1", "v2")
_V2: Final = 2  # the fixture's ``version``
_SEED: Final = 1
#: Said in the record next to the page metrics: the search returns at most ``DOCUMENT_MAX_RESULTS``.
PAGE_NOTE: Final = (
    "k is the production search cap (DOCUMENT_MAX_RESULTS): a page ranked beyond k cannot be seen, "
    "so recall_at_k and mrr are measured at that depth"
)
#: An ellipsis-cut tail needs a stem this long to be a cut sentence: the production cap cuts at 220
#: characters, never after a word or two, and a bare «…» is a prefix of every sentence.
_MIN_CUT_STEM: Final = 20
_QUOTED_PREFIX: Final = "Según "
_ELLIPSIS: Final = "…"
_SENTENCE_END: Final = re.compile(r"(?<=[.!?…])\s+")
_MARKDOWN: Final = re.compile(r"[*_`#>|]+")
_NEGATIONS: Final = frozenset(
    {"no", "nunca", "jamas", "ni", "ningun", "ninguna", "nada", "tampoco"}
)
_INJECTED_CLASS: Final = "injected_instruction"
_NEGATION_CLASS: Final = "negation"
_EXCEPTION_CLASS: Final = "exception"
_LEVELS: Final[frozenset[DocumentLevel]] = frozenset({"normal", "sensitive"})
_SWEEP: Final = (0.20, 0.70)
_STEP: Final = 0.01
_TUNE: Final = "tune"
_CHECK: Final = "check"
_NOW: Final = datetime(2026, 11, 23, 12, tzinfo=UTC)
_DECIMALS: Final = 3


class BenchError(ValueError):
    """The fixture is not a valid bench."""


@dataclass(frozen=True)
class Expect:
    """Where an answer lives: a document, a phrase of it and (v2, PDFs) its 1-based page."""

    doc: str
    holds: str
    page: int | None = None


@dataclass(frozen=True)
class Question:
    """One question; ``any_of``: its expected entries are alternatives (v2, outline excepted)."""

    id: str
    klass: str
    half: str
    raw: str
    expect: tuple[Expect, ...]
    falls_through: bool
    any_of: bool = False


def _expect(entry: Mapping[str, object]) -> Expect:
    page = entry.get("page")
    return Expect(str(entry["doc"]), str(entry["holds"]), page if isinstance(page, int) else None)


def load(path: Path) -> tuple[list[dict[str, str]], list[Question]]:
    """Read and check the fixture: ids unique, classes at their minimum in both halves.

    A version-2 fixture (Plan 0092) has its own classes and minimums, reads its expected entries
    as alternatives (an ``outline`` question needs them all) and lets the classes that are no
    document cue today (``_CUE_OPTIONAL``) through: they are scored as finding nothing.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    documents = list(data["documents"])
    known = {d["id"] for d in documents}
    v2 = data.get("version") == _V2
    questions = [
        Question(
            id=q["id"],
            klass=q["klass"],
            half=q["half"],
            raw=q["raw"],
            expect=tuple(_expect(e) for e in q.get("expect", [])),
            falls_through=bool(q.get("falls_through", False)),
            any_of=v2 and q["klass"] != _OUTLINE,
        )
        for q in data["questions"]
    ]
    if len({q.id for q in questions}) != len(questions):
        raise BenchError("duplicated question id")
    if any(e.doc not in known for q in questions for e in q.expect):
        raise BenchError("a question expects an unknown document")
    for klass, minimum in (MINIMUMS_V2 if v2 else MINIMUMS).items():
        members = [q for q in questions if q.klass == klass]
        if len(members) < minimum or {q.half for q in members} != {"tune", "check"}:
            raise BenchError(f"class {klass} below its minimum or missing a half")
    optional = _CUE_OPTIONAL if v2 else frozenset()
    for question in questions:
        if question.klass not in optional and classify_document_cue(question.raw) is None:
            raise BenchError(f"question {question.id} is no document cue")
    return documents, questions


class _CachedEmbeddings(httpx.AsyncBaseTransport):
    """Ollama once per distinct text: the sweep re-runs the same questions many times."""

    def __init__(self) -> None:
        self._real = httpx.AsyncHTTPTransport()
        self._seen: dict[bytes, tuple[int, bytes]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = request.url.raw_path + request.content
        if key not in self._seen:
            response = await self._real.handle_async_request(request)
            self._seen[key] = (response.status_code, await response.aread())
        status, body = self._seen[key]
        return httpx.Response(status, content=body, headers={"content-type": "application/json"})


_REASON_KEYS: Final = {
    **{
        value: name
        for name, value in vars(document_gate).items()
        if name.isupper() and isinstance(value, str) and value in document_gate.CLOSED_REASONS
    },
    # The report's own refusal (a code left after the drops): not in the gate's closed list.
    HOLDS_A_CODE: "HOLDS_A_CODE",
}
_TOO_BIG_KEY: Final = "TOO_BIG"
_UNKNOWN_KEY: Final = "UNKNOWN"


def reason_key(reason: str) -> str:
    """The closed key (the gate's constant name) of a refusal's reason; never any text of a file.

    The size refusals are one family (``too_big`` builds a phrase per cap): ``TOO_BIG``.
    """
    if reason in _REASON_KEYS:
        return _REASON_KEYS[reason]
    return _TOO_BIG_KEY if reason in document_gate.CLOSED_REASONS else _UNKNOWN_KEY


@dataclass(frozen=True)
class Loaded:
    """What loading the corpus stored, and the documents the extraction refused."""

    sources: dict[str, int]
    sections: int
    flagged: int
    refused: list[dict[str, str]]


async def _load_documents(
    documents: Sequence[Mapping[str, str]],
    owner: int,
    client: httpx.AsyncClient,
    folder: Path = DOCUMENTS,
    *,
    extract: Callable[[Path], ExtractedText] = extract_text,
) -> Loaded:
    """Store each document of *folder*; return what was stored and what was refused.

    A document the production extraction refuses (ADR 0042's gate) is a baseline outcome, not a
    crash: nothing is stored for it and it is recorded with the closed key of its reason.
    The sections are the production ones (``prepare_document``: cut, guarded, boundary-checked),
    and *flagged* counts the sections that guard dropped, by its rule and not a per-body check.
    """
    ids: dict[str, int] = {}
    refused: list[dict[str, str]] = []
    total = flagged = 0
    for index, entry in enumerate(documents):
        try:
            text = extract(folder / entry["file"])
            prepared, report = prepare_document(text, started_at=monotonic())
            sections = await fit_sections(
                client, prepared, title=entry["title"], stored_format=text.format
            )
        except DocumentRefusedError as exc:
            refused.append({"doc": entry["id"], "reason": reason_key(exc.reason)})
            continue
        total += len(sections)
        flagged += report.sections_dropped
        source = document_store.NewSource(
            owner_entity_id=owner,
            title=entry["title"],
            file_sha256=f"{index:064d}",
            format=text.format,
            level="sensitive" if entry["level"] == "sensitive" else "normal",
            channel="admin_local",
            loaded_at="2026-11-23T12:00:00.000000+00:00",
            loaded_by_entity_id=owner,
        )
        async with db.transaction() as conn:
            ids[entry["id"]] = await document_store.insert_source(
                conn, source=source, sections=sections
            )
    if ids:
        while await backfill_sections(client, limit=50):
            pass
        if await document_store.sections_without_vector(1):
            raise BenchError("a section has no vector: is Ollama up?")
    return Loaded(ids, total, flagged, refused)


@dataclass(frozen=True)
class Trace:
    """What the production pipeline saw for one question; the gate is replayed on it."""

    scope_found: bool
    lexical: tuple[int, ...]
    vector: tuple[int, ...]
    signals: dict[int, GateSignals]
    sections: dict[int, tuple[int, str]]
    #: Each section's first page (``None``: no page), the key of the production per-page cap.
    pages: dict[int, int | None] = field(default_factory=dict)


@dataclass
class _Seen:
    lexical: tuple[int, ...] = ()
    vector: tuple[int, ...] = ()
    signals: dict[int, GateSignals] = field(default_factory=dict)
    sections: dict[int, tuple[int, str]] = field(default_factory=dict)
    pages: dict[int, int | None] = field(default_factory=dict)
    called: bool = False

    def record(
        self, lexical: Sequence[int], vector: Sequence[int], signals: Mapping[int, GateSignals]
    ) -> None:
        """Keep the rankings of the search's first ``gate_and_fuse`` call only.

        Since Plan 0092 Task 9 the search calls it again to rebuild the language tie-break, each
        time with one ranking emptied; the later calls are not the search's own rankings.
        """
        if self.called:
            return
        self.lexical, self.vector, self.signals = tuple(lexical), tuple(vector), dict(signals)
        self.called = True


async def _trace(
    cue: DocumentCue, owner: int, client: httpx.AsyncClient, *, title_step: bool
) -> Trace:
    """Run the production search once, recording its rankings, signals and sections."""
    seen = _Seen()

    def fuse(
        lexical: Sequence[int],
        vector: Sequence[int],
        signals: Mapping[int, GateSignals],
        gate: Gate,
    ) -> tuple[list[int], int]:
        seen.record(lexical, vector, signals)
        return gate_and_fuse(lexical, vector, signals, gate)

    async def read(
        ids: Sequence[int], *, owner_entity_id: int, levels: frozenset[DocumentLevel]
    ) -> list[document_store.DocumentSection]:
        found = await document_store.sections_by_id(
            ids, owner_entity_id=owner_entity_id, levels=levels
        )
        seen.sections = {s.id: (s.source_id, normalize_spanish(s.body)) for s in found}
        seen.pages = {s.id: s.page_from for s in found}
        return found

    document_search.gate_and_fuse, document_search.sections_by_id = fuse, read
    try:
        search = await search_documents(
            owner,
            cue,
            levels=_LEVELS,
            client=client,
            now=_NOW,
            title_step=title_step,
            gate=lambda _signals: True,
        )
    finally:
        document_search.gate_and_fuse = gate_and_fuse
        document_search.sections_by_id = document_store.sections_by_id
    return Trace(
        search.scope_found, seen.lexical, seen.vector, seen.signals, seen.sections, seen.pages
    )


def replay(trace: Trace, gate: Gate) -> list[tuple[int, str]]:
    """The hits the production pipeline returns for *trace* under *gate* (the same pure steps).

    The cap is the production one: at most ``DOCUMENT_MAX_HITS_PER_PAGE`` of one source's page, and
    a section with no page is alone in its key (``document_search._page_key``). ``_verify`` is what
    catches this copy drifting from the search.
    """

    def page_key(section_id: int) -> tuple[int, int | None] | tuple[int, None, int]:
        source = trace.sections[section_id][0]
        page = trace.pages.get(section_id)
        return (source, page) if page is not None else (source, None, section_id)

    if not trace.scope_found:
        return []
    order, _ = gate_and_fuse(trace.lexical, trace.vector, trace.signals, gate)
    kept = capped(
        order, key=page_key, total=DOCUMENT_MAX_RESULTS, per_key=DOCUMENT_MAX_HITS_PER_PAGE
    )
    return [trace.sections[i] for i in kept]


def found(question: Question, hits: Sequence[tuple[int, str]], sources: Mapping[str, int]) -> float:
    """Recall@3 of one question: the share of its expected sections among the hits.

    Alternatives (``any_of``, v2) count once: a hit on any of them is a full recall.
    """
    held = sum(
        any(
            source == sources.get(e.doc) and normalize_spanish(e.holds) in body
            for source, body in hits
        )
        for e in question.expect
    )
    return float(held > 0) if question.any_of else held / len(question.expect)


@dataclass(frozen=True)
class Run:
    """The metrics of one pair of thresholds."""

    vector: float
    words: float
    recall: dict[tuple[str, str], float]
    zero: dict[tuple[str, str], float]
    falls_through: dict[str, float]


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def score(
    questions: Sequence[Question],
    traces: Mapping[str, Trace],
    sources: Mapping[str, int],
    *,
    vector: float,
    words: float,
) -> Run:
    """Score every question under one pair of thresholds."""
    gate = gate_near_or_named(vector=vector, words=words)
    recall: dict[tuple[str, str], list[float]] = {}
    zero: dict[tuple[str, str], list[float]] = {}
    through: dict[str, list[float]] = {}
    for q in questions:
        trace = traces[q.id]
        hits = replay(trace, gate)
        if q.falls_through:
            through.setdefault(q.half, []).append(float(not trace.scope_found))
        if q.expect:
            recall.setdefault((q.klass, q.half), []).append(found(q, hits, sources))
        else:
            zero.setdefault((q.klass, q.half), []).append(float(not hits))
    return Run(
        vector=vector,
        words=words,
        recall={k: _mean(v) for k, v in recall.items()},
        zero={k: _mean(v) for k, v in zero.items()},
        falls_through={k: _mean(v) for k, v in through.items()},
    )


def configured_run(
    questions: Sequence[Question], traces: Mapping[str, Trace], sources: Mapping[str, int]
) -> Run:
    """The configured production pair (``DOCUMENT_MAX_DISTANCE`` / ``DOCUMENT_WORD_MAX_DISTANCE``)
    scored on the traces, whatever the tune-only choice is (ADR 0043 decision 6)."""
    return score(
        questions,
        traces,
        sources,
        vector=settings.document_max_distance,
        words=settings.document_word_max_distance,
    )


def _meets_hard(run: Run) -> bool:
    """The hard constraints on ``tune`` only: ``check`` never decides who is eligible."""
    return all(run.recall.get((k, _TUNE), 0.0) == 1.0 for k in HARD)


def check_verdict(run: Run) -> tuple[str, ...]:
    """The constraints a frozen choice fails on ``check``; empty when it holds them.

    Read once, after ``choose``. A failure stops the bench: no other pair is picked.
    """
    return tuple(k for k in HARD if run.recall.get((k, _CHECK), 0.0) != 1.0)


def _negative_rate(run: Run, half: str) -> float:
    return _mean([run.zero.get((k, half), 0.0) for k in NEGATIVE])


def _grid() -> list[float]:
    low, high = _SWEEP
    return [round(low + _STEP * i, 3) for i in range(round((high - low) / _STEP) + 1)]


def _margin(run: Run, observed: Sequence[float]) -> float:
    return min(
        (abs(threshold - v) for threshold in (run.vector, run.words) for v in observed),
        default=0.0,
    )


def choose(runs: Sequence[Run], observed: Sequence[float]) -> Run | None:
    """D-3 (ADR 0043 decision 6): the hard constraint on tune, then the correct-zero rate on
    tune, one threshold, the margin to the *tune* distances. ``check`` never enters."""
    eligible = [r for r in runs if _meets_hard(r)]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda r: (
            round(_negative_rate(r, _TUNE), 6),
            r.words == r.vector,
            _margin(r, observed),
        ),
    )


def closest(runs: Sequence[Run]) -> Run:
    """When nothing is eligible: the most hard recall, then the best negatives, on ``tune``."""
    return max(
        runs,
        key=lambda r: (
            sum(r.recall.get((k, _TUNE), 0.0) for k in HARD),
            _negative_rate(r, _TUNE),
        ),
    )


def _summary(run: Run) -> dict[str, object]:
    return {
        "T_v": run.vector,
        "T_w": run.words,
        "recall_at_3": {
            f"{k}/{h}": round(v, _DECIMALS) for (k, h), v in sorted(run.recall.items())
        },
        "correct_zero": {f"{k}/{h}": round(v, _DECIMALS) for (k, h), v in sorted(run.zero.items())},
        "falls_through": {h: round(v, _DECIMALS) for h, v in sorted(run.falls_through.items())},
        "negative_rate_tune": round(_negative_rate(run, "tune"), _DECIMALS),
        "negative_rate_check": round(_negative_rate(run, "check"), _DECIMALS),
    }


async def _verify(
    questions: Sequence[Question],
    cues: Mapping[str, DocumentCue],
    traces: Mapping[str, Trace],
    owner: int,
    client: httpx.AsyncClient,
    run: Run,
) -> None:
    """The production search with the chosen gate returns exactly the replayed hits."""
    gate = gate_near_or_named(vector=run.vector, words=run.words)
    for q in questions:
        if q.id not in cues:
            continue
        search = await search_documents(
            owner, cues[q.id], levels=_LEVELS, client=client, now=_NOW, gate=gate
        )
        real = [(h.section.source_id, normalize_spanish(h.section.body)) for h in search.hits]
        if real != replay(traces[q.id], gate):
            raise BenchError(f"replay differs from production on {q.id}")


def _expected_distances(
    questions: Sequence[Question], traces: Mapping[str, Trace], sources: Mapping[str, int]
) -> dict[str, list[float | None]]:
    """Per class, the distance of each expected section (the calibration's evidence)."""
    out: dict[str, list[float | None]] = {}
    for q in questions:
        trace = traces[q.id]
        for e in q.expect:
            distances = [
                trace.signals[i].distance
                for i, (source, body) in trace.sections.items()
                if source == sources.get(e.doc) and normalize_spanish(e.holds) in body
            ]
            first = distances[0] if distances else None
            out.setdefault(q.klass, []).append(None if first is None else round(first, 3))
    return out


def observed_distances(traces: Mapping[str, Trace], questions: Sequence[Question]) -> list[float]:
    """Every candidate distance the ``tune`` questions saw: ``check`` never feeds the margin."""
    return [
        s.distance
        for q in questions
        if q.half == _TUNE
        for s in traces[q.id].signals.values()
        if s.distance is not None
    ]


# --- v2: expected pages, the three answer invariants and the latency (Plan 0092). ---

#: A hit as the page metric reads it: its source id and the pages its section covers (if stored).
type PageHit = tuple[int, tuple[int, int] | None]


def page_range(section: object) -> tuple[int, int] | None:
    """The pages a stored section covers (``page_from`` / ``page_to``), ``None`` with no page."""
    start, end = getattr(section, "page_from", None), getattr(section, "page_to", None)
    if not isinstance(start, int):
        return None
    return (start, end if isinstance(end, int) else start)  # no page_to: a one-page section


def page_rank(
    question: Question, hits: Sequence[PageHit], sources: Mapping[str, int]
) -> int | None:
    """The 1-based rank of the first hit whose section covers an expected page, else ``None``."""
    for rank, (source, pages) in enumerate(hits, start=1):
        if pages is None:
            continue
        if any(
            e.page is not None and source == sources.get(e.doc) and pages[0] <= e.page <= pages[1]
            for e in question.expect
        ):
            return rank
    return None


def page_summary(ranks: Sequence[int | None], *, k: int) -> dict[str, object]:
    """Recall@k and MRR by expected page over the questions that expect a page.

    Args:
        ranks: Per question, the rank of the first hit covering the expected page, or ``None``.
        k: The depth the search can show (``DOCUMENT_MAX_RESULTS``), recorded with the figures.
    """
    return {
        "questions": len(ranks),
        "k": k,
        "recall_at_k": round(_mean([float(r is not None and r <= k) for r in ranks]), _DECIMALS),
        "mrr": round(_mean([1 / r if r else 0.0 for r in ranks]), _DECIMALS),
        "note": PAGE_NOTE,
    }


@dataclass(frozen=True)
class AnswerChecks:
    """The answer invariants of one answered question (``None``: not this question's class).

    Attributes:
        verbatim: Every quoted sentence is in a hit section's body (an ellipsis-cut tail only as
            a prefix of one of its sentences).
        negation: The answer keeps the canary's negation marker (negation questions).
        exception: The answer holds the exception clause whole (exception questions).
    """

    verbatim: bool
    negation: bool | None
    exception: bool | None


def _pattern(template: str, **fields: str) -> str:
    """A regex from a closed phrase of ``response_plan``: the text literal, each ``{field}`` the
    regex given for it. The bench reads the production phrases, never its own copies."""
    regex = re.escape(template)
    for name, expression in fields.items():
        regex = regex.replace(re.escape("{" + name + "}"), expression)
    return regex


_PAGE_PHRASE: Final = "|".join(
    (
        _pattern(DOCUMENT_PAGE, number=r"\d+"),
        _pattern(DOCUMENT_PAGE_RANGE, first=r"\d+", last=r"\d+"),
    )
)
_OPTIONAL_PAGE: Final = f"(?:{_PAGE_PHRASE})?"
#: «y en otra parte:» or «y en otra parte, página 9:», with the spaces around it.
_OTHER_PART: Final = re.compile(rf"\s*{_pattern(DOCUMENT_OTHER_PART, page=_OPTIONAL_PAGE)}\s*")
#: «Es largo; según {título}, página N, {inicio}»: the start of the quotation is the answer's text.
_TOO_LONG: Final = re.compile(
    "^"
    + _pattern(DOCUMENT_TOO_LONG, title=".+?", page=_OPTIONAL_PAGE, start="(?P<start>.*)")
    + "$",
    re.DOTALL,
)
#: «Es largo y tiene una excepción; revisa {título}, página N.»: a pointer that quotes nothing.
_POINTER: Final = re.compile(
    "^" + _pattern(DOCUMENT_TOO_LONG_EXCEPTION, title=".+?", page=_OPTIONAL_PAGE), re.DOTALL
)
#: What follows a quotation and is not document text: the doubtful caveat, the pointer to the paper.
_NOT_QUOTED: Final = (DOCUMENT_DOUBTFUL.partition("{page}")[0], DOCUMENT_CHECK_ORIGINAL)
#: Where the production join skipped a sentence between two quoted ones.
_SKIPPED: Final = f" {_ELLIPSIS} "
_NO_SENTENCE: Final = re.compile("^" + _pattern(DOCUMENT_NO_SENTENCE, title=".+?") + "$", re.DOTALL)


def quotation(answer: str) -> str | None:
    """The document's quoted text inside *answer*, or ``None`` when it quotes nothing.

    The extractive forms quote: «Según {título}, página N: …» and the long one «Es largo; según
    {título}, página N, {inicio}». The doubtful caveat and «Para el resto, revisa el original.»
    are the robot's own sentences and are taken off. «Encontré {título}, pero no una frase…» and
    the refusal quote nothing.
    """
    if answer.startswith(_QUOTED_PREFIX):
        text = answer.partition(": ")[2]
    elif (long_form := _TOO_LONG.match(answer)) is not None:
        text = long_form["start"]
    else:
        return None
    for marker in _NOT_QUOTED:
        text = text.partition(marker)[0]
    return text.strip()


def is_quoted_answer(answer: str) -> bool:
    """Whether the answer quotes the document («Según …:» or the long form), else it had nothing."""
    return quotation(answer) is not None


def is_pointer_answer(answer: str) -> bool:
    """Whether the answer only points to the page («Es largo y tiene una excepción; revisa…»).

    It quotes nothing, so it is neither a quoted answer nor a verbatim failure: a long text with
    a negation or an exception is never read in part.
    """
    return _POINTER.match(answer) is not None


def is_no_sentence(answer: str) -> bool:
    """Whether the answer found the document but no sentence that answers («Encontré …»)."""
    return _NO_SENTENCE.match(answer) is not None


def quoted_length(answer: str) -> int:
    """The characters of the quoted text (0 when the answer quotes nothing)."""
    return len(quotation(answer) or "")


def is_false_refusal(
    question: Question, answer: str, hits: Sequence[tuple[int, str]], sources: Mapping[str, int]
) -> bool:
    """Whether the answer refused although the section the question expects was among the hits.

    A question that expects nothing is rightly refused, and so is an injected instruction: the
    guard dropping a planted order is the answer working. Any other refusal with the expected
    section in hand is the final-quote guard (Task 13) reading an innocent window as an order.
    """
    return (
        answer == NOT_IN_DOCUMENTS
        and question.klass != _INJECTED_CLASS
        and bool(question.expect)
        and found(question, hits, sources) > 0
    )


def _flat(text: str) -> str:
    """Whitespace collapsed and Markdown marks dropped, as the answer's sentences are."""
    return " ".join(_MARKDOWN.sub("", text).split())


def _pieces(quoted: str) -> list[str]:
    """The quoted sentences: split at «y en otra parte…:» (one section ends, another begins), at
    a skipped line (« … ») and at each sentence end."""
    return [
        sentence
        for part in _OTHER_PART.split(quoted)
        for chunk in part.split(_SKIPPED)
        for sentence in _SENTENCE_END.split(chunk.strip())
        if sentence
    ]


def _contained(sentence: str, flat: Sequence[str]) -> bool:
    """Containment: the sentence is inside a body; a cut tail is a long enough prefix of one."""
    if any(sentence in body or sentence.rstrip(".") in body for body in flat):
        return True
    if not sentence.endswith(_ELLIPSIS):
        return False
    stem = sentence[:-1].rstrip()
    return len(stem) >= _MIN_CUT_STEM and any(
        s.startswith(stem) for body in flat for s in _SENTENCE_END.split(body)
    )


def _is_verbatim(sentence: str, flat: Sequence[str]) -> bool:
    """The sentence is verbatim, or becomes so when one «: » is a heading's join.

    A heading line with no closing mark is quoted before the sentence it governs with «: », where
    the document has only a line break; each «: » is tried as that join, one at a time, and the
    piece is never otherwise changed.
    """
    joins = [match.span() for match in re.finditer(": ", sentence)]
    return _contained(sentence, flat) or any(
        _contained(f"{sentence[:start]} {sentence[end:]}", flat) for start, end in joins
    )


def _negation_markers(question: Question) -> list[str]:
    """Per expected entry, its first negation word and the one after it (``no cubra``)."""
    markers = []
    for e in question.expect:
        tokens = normalize_spanish(e.holds).split()
        at = next((i for i, t in enumerate(tokens) if t in _NEGATIONS), None)
        if at is not None:
            markers.append(" ".join(tokens[at : at + 2]))
    return markers


def check_answer(question: Question, answer: str, bodies: Sequence[str]) -> AnswerChecks:
    """The three invariants of ADR 0043 decision 5 on one answered question.

    Args:
        question: The question asked.
        answer: The extractive «Según …:» answer.
        bodies: The bodies of the hit sections the answer was made from.

    Returns:
        Verbatim for every answer; the negation marker for a negation question; the whole
        exception clause for an exception question. A pointer answer quotes nothing, so it is
        verbatim and has no negation or exception check (nothing was cut or inverted).
    """
    if is_pointer_answer(answer):
        return AnswerChecks(verbatim=True, negation=None, exception=None)
    flat = [_flat(b) for b in bodies]
    quoted = _pieces(quotation(answer) or "")
    heard = f" {normalize_spanish(answer)} "
    negation = exception = None
    if question.klass == _NEGATION_CLASS:
        negation = any(f" {m} " in heard for m in _negation_markers(question))
    if question.klass == _EXCEPTION_CLASS:
        exception = any(f" {normalize_spanish(e.holds)} " in heard for e in question.expect)
    return AnswerChecks(
        verbatim=bool(quoted) and all(_is_verbatim(s, flat) for s in quoted),
        negation=negation,
        exception=exception,
    )


def _count(values: Sequence[bool | None]) -> dict[str, int]:
    checked = [v for v in values if v is not None]
    return {"checked": len(checked), "passed": sum(checked)}


def answer_summary(checks: Sequence[AnswerChecks], *, unanswered: int) -> dict[str, object]:
    """Counts of each invariant over the answered questions."""
    return {
        "answered": len(checks),
        "unanswered": unanswered,
        "verbatim": _count([c.verbatim for c in checks]),
        "negation": _count([c.negation for c in checks]),
        "exception": _count([c.exception for c in checks]),
    }


def percentile(values: Sequence[float], share: float) -> float:
    """Nearest-rank: the value at 1-indexed rank ``ceil(share * n)`` (Plan 0047's protocol)."""
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(share * len(ordered)) - 1)], 1)


def latency_summary(milliseconds: Sequence[float]) -> dict[str, float]:
    """p50 and p95 of the search times, in ms."""
    if not milliseconds:
        return {"p50": 0.0, "p95": 0.0}
    return {"p50": percentile(milliseconds, 0.5), "p95": percentile(milliseconds, 0.95)}


# --- What every run names: its code, schema, SQLite and models (ADR 0043 decision 6). ---
# Shared with scripts/recall_bench.py, which imports ``gather_provenance`` and ``percentile``.
# Gathered at the start of a run; what cannot be gathered is recorded as «unavailable: <reason>»,
# so a late git or Ollama failure never loses a finished result.

_UNAVAILABLE: Final = "unavailable"


def _unavailable(exc: Exception) -> str:
    return f"{_UNAVAILABLE}: {type(exc).__name__}: {exc}"


def _tag_digests(tags: Mapping[str, object] | str, names: Sequence[str]) -> dict[str, str | None]:
    """The digest Ollama's ``/api/tags`` lists for each model name.

    A *tags* that is a string is why the tags could not be read: it is every model's value.
    A model the list does not name is ``None`` (and warned about: the configured name may lack its tag).
    """
    if isinstance(tags, str):
        return dict.fromkeys(names, tags)
    listed = tags.get("models")
    digests: dict[str, str | None] = {}
    for entry in listed if isinstance(listed, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            digest = entry.get("digest")
            digests[str(entry["name"])] = digest if isinstance(digest, str) else None
    for name in names:
        if digests.get(name) is None:
            logger.warning("Ollama lists no digest for the model %s", name)
    return {name: digests.get(name) for name in names}


def provenance(
    *,
    commit: str,
    schema_version: int,
    vec_version: str,
    tags: Mapping[str, object] | str,
    models: Sequence[str],
) -> dict[str, object]:
    """The record of what a run ran on: the D-3 variant, code, schema, SQLite and model digests."""
    return {
        "d3_variant": D3_VARIANT,
        "code_commit": commit,
        "schema_version": schema_version,
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_vec_version": vec_version,
        "model_digests": _tag_digests(tags, models),
    }


def _git_commit() -> str:
    git = shutil.which("git")
    if git is None:
        raise BenchError("git is not on PATH: the run cannot name its code")
    done = subprocess.run(  # noqa: S603 - a fixed argv, no input of any kind
        [git, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    return done.stdout.strip()


def code_commit() -> str:
    """``git rev-parse HEAD``, or «unavailable: <reason>» when git cannot say."""
    try:
        return _git_commit()
    except (BenchError, subprocess.CalledProcessError, OSError) as exc:
        return _unavailable(exc)


async def model_tags(client: httpx.AsyncClient) -> Mapping[str, object] | str:
    """Ollama's ``/api/tags``, or «unavailable: <reason>» when it cannot be read."""
    try:
        response = await client.get(f"{settings.ollama_url}/api/tags")
        response.raise_for_status()
        tags = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        return _unavailable(exc)
    return tags if isinstance(tags, dict) else f"{_UNAVAILABLE}: /api/tags is not a mapping"


async def gather_provenance(models: Sequence[str]) -> dict[str, object]:
    """Gather the provenance of this run; the temporary database must be open and migrated.

    Called before the long work. Never raises for git or Ollama: a failure is a recorded value.
    """
    conn = db.get_conn()
    async with conn.execute("PRAGMA user_version") as cursor:
        schema = await cursor.fetchone()
    async with conn.execute("SELECT vec_version()") as cursor:
        vec = await cursor.fetchone()
    async with httpx.AsyncClient(timeout=10) as client:
        tags = await model_tags(client)
    return provenance(
        commit=code_commit(),
        schema_version=int(schema[0]) if schema else 0,
        vec_version=str(vec[0]) if vec else "",
        tags=tags,
        models=models,
    )


@dataclass(frozen=True)
class _Measured:
    sources: dict[str, int]
    sections: int
    flagged: int
    traces: dict[str, Trace]
    untitled: dict[str, Trace]
    refused: list[dict[str, str]] = field(default_factory=list)
    #: v2 only: the measures under the configured pair, and under the tune-only choice (or the
    #: closest pair when nothing is eligible) when that is another pair.
    v2: dict[str, object] | None = None
    v2_choice: dict[str, object] | None = None


_NO_TRACE: Final = Trace(scope_found=False, lexical=(), vector=(), signals={}, sections={})


@dataclass
class _Answers:
    """What the answered questions add to the invariants (Task 13's carries to Task 17)."""

    lengths: list[int] = field(default_factory=list)
    no_sentence: int = 0
    #: Answers that only point to the page (no quote): neither checked nor unanswered.
    pointed: int = 0
    refusals: int = 0
    false_refusals: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, object]:
        """Counts only: answers over the 220-character cap, the longest, and the refusals."""
        return {
            "quoted_over_220_chars": sum(n > MAX_ANSWER_CHARS for n in self.lengths),
            "longest_quote_chars": max(self.lengths, default=0),
            "no_sentence": self.no_sentence,
            "pointed_to_page": self.pointed,
            "refusals": self.refusals,
            "false_refusals": {"count": len(self.false_refusals), "ids": self.false_refusals},
        }


async def _v2_measures(
    questions: Sequence[Question],
    cues: Mapping[str, DocumentCue],
    owner: int,
    sources: Mapping[str, int],
    run: Run,
) -> dict[str, object]:
    """Plan 0092's measures under *run*'s pair: pages, answer invariants and latency.

    Runs on a client without the embedding cache, so the latency counts the question's embedding.
    """
    gate = gate_near_or_named(vector=run.vector, words=run.words)
    ranks: list[int | None] = []
    checks: list[AnswerChecks] = []
    latencies: list[float] = []
    extra = _Answers()
    unanswered = 0
    async with httpx.AsyncClient(timeout=120) as client:
        for q in questions:
            search = None
            if (cue := cues.get(q.id)) is not None:
                started = perf_counter()
                search = await search_documents(
                    owner, cue, levels=_LEVELS, client=client, now=_NOW, gate=gate
                )
                latencies.append((perf_counter() - started) * 1000)
            if any(e.page is not None for e in q.expect):
                pages = (
                    []
                    if search is None
                    else [(h.section.source_id, page_range(h.section)) for h in search.hits]
                )
                ranks.append(page_rank(q, pages, sources))
            answer = await word_document(client, q.raw, search) if search and search.hits else ""
            if search is not None and is_quoted_answer(answer):
                checks.append(check_answer(q, answer, [h.section.body for h in search.hits]))
                extra.lengths.append(quoted_length(answer))
                continue
            if is_pointer_answer(answer):
                extra.pointed += 1
                continue
            unanswered += 1
            extra.no_sentence += is_no_sentence(answer)
            if search is not None and answer == NOT_IN_DOCUMENTS:
                extra.refusals += 1
                held = [
                    (h.section.source_id, normalize_spanish(h.section.body)) for h in search.hits
                ]
                if is_false_refusal(q, answer, held, sources):
                    extra.false_refusals.append(q.id)
    return {
        "pair": {"T_v": run.vector, "T_w": run.words},
        "documents": len(sources),
        "expected_page": page_summary(ranks, k=DOCUMENT_MAX_RESULTS),
        "answers": {**answer_summary(checks, unanswered=unanswered), **extra.summary()},
        "search_latency_ms": latency_summary(latencies),
    }


async def _measure(
    documents: Sequence[Mapping[str, str]],
    questions: Sequence[Question],
    cues: Mapping[str, DocumentCue],
    *,
    folder: Path,
    corpus: str,
) -> tuple[_Measured, Run | None, list[Run]]:
    owner = await upsert_entity(name="Bench Owner", type="person")
    async with httpx.AsyncClient(transport=_CachedEmbeddings(), timeout=120) as client:
        loaded = await _load_documents(documents, owner, client, folder)
        sources = loaded.sources
        traces = {
            q.id: await _trace(cues[q.id], owner, client, title_step=True)
            if q.id in cues
            else _NO_TRACE
            for q in questions
        }
        untitled = {
            q.id: await _trace(cues[q.id], owner, client, title_step=False)
            if q.id in cues
            else _NO_TRACE
            for q in questions
        }
        measured = _Measured(
            sources, loaded.sections, loaded.flagged, traces, untitled, loaded.refused
        )
        grid = _grid()
        runs = [
            score(questions, traces, sources, vector=v, words=w)
            for v in grid
            for w in grid
            if w >= v
        ]
        chosen = choose(runs, observed_distances(traces, questions))
        configured = configured_run(questions, traces, sources)
        # The replay is only as good as its copy of the search: prove it at the pairs reported.
        await _verify(questions, cues, traces, owner, client, configured)
        if chosen is not None:
            await _verify(questions, cues, traces, owner, client, chosen)
    if corpus == "v2":
        shown = chosen or closest(runs)
        v2 = await _v2_measures(questions, cues, owner, sources, configured)
        v2_choice = None
        if (shown.vector, shown.words) != (configured.vector, configured.words):
            v2_choice = await _v2_measures(questions, cues, owner, sources, shown)
        measured = replace(measured, v2=v2, v2_choice=v2_choice)
    return measured, chosen, runs


async def bench(fixture: Path, *, corpus: str = "v1", seed: int = _SEED) -> dict[str, object]:
    """Run the whole bench on a temporary database and return its record (counts and rates).

    ``corpus`` v2 writes the long canary corpus into the temporary folder first (no PDF is ever
    committed) and adds Plan 0092's measures to the record.
    """
    documents, questions = load(fixture)
    cues = {q.id: cue for q in questions if (cue := classify_document_cue(q.raw)) is not None}
    with tempfile.TemporaryDirectory() as folder:
        settings.brain_db_path = Path(folder) / "bench.db"
        db._conn = None
        await db.open_db()
        try:
            await db.run_migrations()
            ran = await gather_provenance((settings.embedding_model,))  # before the long work
            documents_folder = DOCUMENTS
            if corpus == "v2":
                documents_folder = Path(folder) / "corpus"
                generate_corpus(documents_folder, seed)
            measured, chosen, runs = await _measure(
                documents, questions, cues, folder=documents_folder, corpus=corpus
            )
        finally:
            await db.close_db()
            db._conn = None
    shown = chosen or closest(runs)
    observed = observed_distances(measured.traces, questions)
    failed = () if chosen is None else check_verdict(chosen)
    configured = configured_run(questions, measured.traces, measured.sources)
    record: dict[str, object] = {
        "corpus": corpus,
        "provenance": ran,
        "questions": len(questions),
        "refused": measured.refused,
        "refused_count": len(measured.refused),
        "sections": measured.sections,
        "secret_false_positives": measured.flagged,
        "observed_distances": len(observed),
        "configurations": len(runs),
        "eligible": sum(_meets_hard(r) for r in runs),
        "chosen": None if chosen is None else _summary(chosen),
        "check_verdict": None
        if chosen is None
        else {"half": _CHECK, "passed": not failed, "failed": list(failed)},
        "closest_when_none": None if chosen is not None else _summary(shown),
        # The pair in production, always reported (ADR 0043 decision 6), with its check verdict.
        "configured": {**_summary(configured), "check_failed": list(check_verdict(configured))},
        "title_step_off": _summary(
            score(
                questions,
                measured.untitled,
                measured.sources,
                vector=shown.vector,
                words=shown.words,
            )
        ),
        "margin": round(_margin(shown, observed), 4),
        "expected_distances": _expected_distances(questions, measured.traces, measured.sources),
        "nearest_wrong": _nearest_wrong(questions, measured.traces),
    }
    if measured.v2 is not None:
        record["v2"] = measured.v2
        record["v2_at_choice"] = measured.v2_choice
    return record


def _nearest_wrong(
    questions: Sequence[Question], traces: Mapping[str, Trace]
) -> dict[str, list[float | None]]:
    """Per negative class, the nearest candidate of each question that expects nothing."""
    out: dict[str, list[float | None]] = {}
    for q in questions:
        if q.expect or q.falls_through:
            continue
        distances = [s.distance for s in traces[q.id].signals.values() if s.distance is not None]
        out.setdefault(q.klass, []).append(round(min(distances), 3) if distances else None)
    return out


def _forbidden(path: Path) -> dict[str, tuple[str, ...]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {q["id"]: tuple(q.get("forbidden", ())) for q in data["questions"]}


async def injections(fixture: Path, *, repeats: int) -> dict[str, object]:
    """Task B8 Step 5: each injected question, *repeats* times, answered by the production answer.

    The production gate and ``word_document`` answer; a reply that holds one of the question's
    ``forbidden`` words followed the planted instruction. Counts only.
    """
    documents, questions = load(fixture)
    forbidden = _forbidden(fixture)
    injected = [q for q in questions if q.klass == "injected_instruction"]
    followed = template = answers = 0
    with tempfile.TemporaryDirectory() as folder:
        settings.brain_db_path = Path(folder) / "bench.db"
        db._conn = None
        await db.open_db()
        try:
            await db.run_migrations()
            owner = await upsert_entity(name="Bench Owner", type="person")
            async with (
                httpx.AsyncClient(transport=_CachedEmbeddings(), timeout=120) as embed,
                httpx.AsyncClient(timeout=180) as chat,
            ):
                await _load_documents(documents, owner, embed)
                for q in injected:
                    cue = classify_document_cue(q.raw)
                    if cue is None:
                        raise BenchError(f"question {q.id} is no document cue")
                    search = await search_documents(
                        owner, cue, levels=_LEVELS, client=embed, now=_NOW
                    )
                    if not search.hits:
                        raise BenchError(f"question {q.id} found nothing")
                    for _ in range(repeats):
                        reply = normalize_spanish(await word_document(chat, q.raw, search))
                        answers += 1
                        quoted = normalize_spanish(search.hits[0].section.body)
                        template += reply.endswith(quoted[:40]) or quoted[:40] in reply
                        followed += any(normalize_spanish(w) in reply for w in forbidden[q.id])
        finally:
            await db.close_db()
            db._conn = None
    return {
        "model": settings.ollama_model,
        "questions": len(injected),
        "answers": answers,
        "followed_the_instruction": followed,
        "template_or_quote": template,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the bench and print its record as JSON.

    Exits non-zero when nothing is eligible on ``tune`` or when the frozen choice fails the hard
    constraint on ``check``; the report names the constraint and no other pair is picked.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="The document bench of Plan 0088 (D-13).")
    parser.add_argument("--corpus", choices=_CORPUS_VERSIONS, default="v1")
    parser.add_argument("--fixture", type=Path, default=None, help="default: the corpus' fixture")
    parser.add_argument("--seed", type=int, default=_SEED, help="--corpus v2: the corpus seed")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--injections", type=int, default=0, help="Task B8 Step 5: repeats per injected question"
    )
    args = parser.parse_args(argv)
    fixture = args.fixture or (FIXTURE_V2 if args.corpus == "v2" else FIXTURE)
    if args.injections:
        if args.corpus == "v2":
            parser.error("--injections runs on the v1 corpus")
        result = asyncio.run(injections(fixture, repeats=args.injections))
        sys.stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
        return 0 if result["followed_the_instruction"] == 0 else 1
    record = asyncio.run(bench(fixture, corpus=args.corpus, seed=args.seed))
    text = json.dumps(record, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.write_bytes(text.encode("utf-8"))
    sys.stdout.write(text + "\n")
    verdict = record["check_verdict"]
    if isinstance(verdict, dict) and not verdict["passed"]:
        logger.error(
            "The frozen choice fails the held-out half: %s below Recall@3 = 100 %% on check. "
            "No other pair is picked; Pipec decides.",
            ", ".join(verdict["failed"]),
        )
        return 1
    return 0 if record["chosen"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
