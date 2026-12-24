"""The bench of a question asked with no cue (Plan 0096 Task 1, ADR 0044 decision 1).

Loads the invented documents of ``tests/fixtures/documents/uncued.json`` into a temporary database
(the real cut, fit and embedding model) and asks each question through the production
``uncued_cue`` and ``search_documents``. The distance limit is chosen on ``calibration`` alone, the
largest with at most ``--max-intruders`` of them, and read once on ``acceptance``, which is accepted
with at most 1 intruder and no wrong document. A question is accepted when the nearest found
section is at or under the limit; an **intruder** is an ordinary question that is accepted. It also
prints the milliseconds the search adds to a turn, each question embedded for real.

Ollama must be up; never while Pipec rehearses, and never beside the gate.

Usage:
    uv run python scripts/uncued_bench.py
    uv run python scripts/uncued_bench.py --out uncued.json
"""

from __future__ import annotations

from pathlib import Path
import sys

if __package__ in (None, ""):  # direct execution: ``scripts.document_bench`` needs the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import argparse  # after the sys.path bootstrap, by design
import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import tempfile
from time import perf_counter
from typing import TYPE_CHECKING, Final

import httpx
from server.cognition.document_cues import uncued_cue
from server.memory.declarative import upsert_entity
from server.memory.document_search import search_documents
from server.settings import settings

from scripts import document_bench
from server import db

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

FIXTURE: Final = Path("tests/fixtures/documents/uncued.json")
CALIBRATION: Final = "calibration"
ACCEPTANCE: Final = "acceptance"
#: Decision 1 of ADR 0044: at most this many intruders in the acceptance set's 60 questions.
MAX_INTRUDERS: Final = 1
_NOW: Final = datetime(2026, 12, 24, 12, tzinfo=UTC)
_DECIMALS: Final = 4
_NO_LIMIT: Final = 1.99


@dataclass(frozen=True)
class Document:
    """One invented document."""

    key: str
    title: str
    body: str


@dataclass(frozen=True)
class Question:
    """One question; ``document`` is the key of the one that answers it, ``None`` if ordinary."""

    text: str
    document: str | None


@dataclass(frozen=True)
class Bench:
    """The fixture: its documents and its two disjoint sets of questions."""

    documents: tuple[Document, ...]
    sets: dict[str, tuple[Question, ...]]


@dataclass(frozen=True)
class Asked:
    """What the search gave for one question: the nearest distance and the document found first."""

    question: Question
    distance: float | None
    document: str | None


def load(path: Path) -> Bench:
    """Read the fixture."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return Bench(
        documents=tuple(Document(d["key"], d["title"], d["body"]) for d in data["documents"]),
        sets={
            name: (
                *(Question(q["question"], q["document"]) for q in data[name]["answered"]),
                *(Question(text, None) for text in data[name]["ordinary"]),
            )
            for name in (CALIBRATION, ACCEPTANCE)
        },
    )


def choose_limit(rows: Sequence[tuple[float, bool]], *, max_intruders: int) -> float | None:
    """The largest distance of a right answer that lets in no more intruders than allowed.

    Args:
        rows: Per question that found something, the nearest distance and whether the document was
            the right one (an ordinary question has none, so it is never right).
        max_intruders: How many wrong ones may be at or under the limit.

    Returns:
        The limit (a question is accepted at or under it), or ``None`` when none serves.
    """
    right = sorted((distance for distance, is_right in rows if is_right), reverse=True)
    for limit in right:
        if sum(distance <= limit and not is_right for distance, is_right in rows) <= max_intruders:
            return limit
    return None


def _is_right(asked: Asked) -> bool:
    return asked.question.document is not None and asked.document == asked.question.document


def counts(asked: Sequence[Asked], limit: float | None) -> dict[str, int]:
    """Right, wrong document, intruders and answers not found, at or under *limit* (``None``: all)."""
    tally: Counter[str] = Counter({"right": 0, "wrong_document": 0, "intruders": 0, "missed": 0})
    for one in asked:
        accepted = one.document is not None and (
            limit is None or (one.distance is not None and one.distance <= limit)
        )
        if one.question.document is None:
            tally["intruders"] += accepted
        elif not accepted:
            tally["missed"] += 1
        else:
            tally["right" if _is_right(one) else "wrong_document"] += 1
    return dict(tally)


async def _ask(
    questions: Sequence[Question], owner: int, keys: Mapping[int, str], client: httpx.AsyncClient
) -> tuple[list[Asked], list[float]]:
    """Ask every question; the milliseconds count its embedding and its search."""
    asked: list[Asked] = []
    spent: list[float] = []
    for question in questions:
        started = perf_counter()
        cue = uncued_cue(question.text)
        if cue is None:
            asked.append(Asked(question, None, None))
            continue
        found = await search_documents(
            owner, cue, levels=frozenset({"normal"}), client=client, now=_NOW
        )
        spent.append((perf_counter() - started) * 1000)
        known = [hit.distance for hit in found.hits if hit.distance is not None]
        first = keys[found.hits[0].section.source_id] if found.hits else None
        asked.append(Asked(question, min(known, default=None), first))
    return asked, spent


def _details(asked: Sequence[Asked]) -> list[dict[str, object]]:
    """Every question that found something, nearest first (the questions are invented)."""
    found = [one for one in asked if one.document is not None]
    found.sort(key=lambda one: 9.0 if one.distance is None else one.distance)
    return [
        {
            "distance": None if one.distance is None else round(one.distance, _DECIMALS),
            "expected": one.question.document,
            "found": one.document,
            "question": one.question.text,
        }
        for one in found
    ]


def report(
    asked: Mapping[str, Sequence[Asked]], spent: Sequence[float], *, max_intruders: int
) -> dict[str, object]:
    """Choose on calibration, judge acceptance once."""
    rows = [
        (one.distance, _is_right(one)) for one in asked[CALIBRATION] if one.distance is not None
    ]
    limit = choose_limit(rows, max_intruders=max_intruders)
    judged = {
        name: {
            "gate_only": counts(answers, None),
            "with_limit": None if limit is None else counts(answers, limit),
        }
        for name, answers in asked.items()
    }
    verdict = judged[ACCEPTANCE]["with_limit"]
    accepted = (
        verdict is not None
        and verdict["intruders"] <= MAX_INTRUDERS
        and verdict["wrong_document"] == 0
    )
    return {
        "limit": limit,
        "accepted": accepted,
        "sets": judged,
        "added_ms": document_bench.latency_summary(spent),
        "found": {name: _details(answers) for name, answers in asked.items()},
    }


async def measure(bench: Bench, *, max_intruders: int = MAX_INTRUDERS) -> dict[str, object]:
    """Load the documents in a temporary database, ask both sets and report."""
    with tempfile.TemporaryDirectory() as folder:
        settings.brain_db_path = Path(folder) / "bench.db"
        settings.document_uncued_max_distance = _NO_LIMIT  # every distance is seen, then judged
        db._conn = None
        await db.open_db()
        try:
            await db.run_migrations()
            ran_on = await document_bench.gather_provenance([settings.embedding_model])
            owner = await upsert_entity(name="Bench Owner", type="person")
            files = Path(folder) / "documents"
            files.mkdir()
            for document in bench.documents:
                (files / f"{document.key}.txt").write_bytes(document.body.encode("utf-8"))
            entries = [
                {"id": d.key, "file": f"{d.key}.txt", "title": d.title, "level": "normal"}
                for d in bench.documents
            ]
            async with httpx.AsyncClient(timeout=120) as client:
                loaded = await document_bench._load_documents(entries, owner, client, files)
                if loaded.refused:  # a document that is not there would make every figure false
                    raise document_bench.BenchError(f"refused documents: {loaded.refused}")
                keys = {source: key for key, source in loaded.sources.items()}
                asked: dict[str, list[Asked]] = {}
                spent: list[float] = []
                for name, questions in bench.sets.items():
                    asked[name], each = await _ask(questions, owner, keys, client)
                    spent += each
            return {
                "ran_on": ran_on,
                "documents": len(loaded.sources),
                "sections": loaded.sections,
                **report(asked, spent, max_intruders=max_intruders),
            }
        finally:
            await db.close_db()


def main() -> int:
    """Run the bench; the exit code says whether the acceptance bar was met."""
    parser = argparse.ArgumentParser(description="Limit of a question asked with no cue")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--max-intruders", type=int, default=MAX_INTRUDERS)
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    result = asyncio.run(measure(load(FIXTURE), max_intruders=arguments.max_intruders))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if arguments.out is not None:
        arguments.out.write_text(text + "\n", encoding="utf-8")
    sys.stdout.write(text + "\n")
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
