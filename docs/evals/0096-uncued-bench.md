# 0096 — The limit of a question asked with no cue

- **Date:** 2026-12-24. **Plan:** [0096](../plans/open/0096-documents-and-memories-inside-the-conversation.md),
  Task 1. **Decision:** [ADR 0044](../adr/0044-documents-inside-the-conversation.md) decision 1.
- **Instrument:** `scripts/uncued_bench.py` over `tests/fixtures/documents/uncued.json`; the
  production cut, cue (`uncued_cue`) and search (`search_documents`) on a temporary database.
- **Ran on:** schema 27, SQLite 3.49.1, `sqlite-vec` 0.1.9, `granite-embedding:278m`
  (`1a37926bf842`), the project's laptop.

## Result

> **Later the same day:** on the robot this did not hold for definition questions, which this bench
> barely has, and Pipec keeps the switch off ([record](0096-inside-the-conversation-acceptance.md)).

**Accepted.** `DOCUMENT_UNCUED_MAX_DISTANCE=0.281`. The switch `DOCUMENT_UNCUED_ENABLED` may be
recommended on; it stays off by default until Pipec turns it on.

| Set | Rule | Right document | Wrong document | Not found | Intruders |
|---|---|---|---|---|---|
| `calibration` (chosen on it) | document gate alone | 29 of 30 | 0 | 1 | 8 of 60 |
| `calibration` | the gate and 0.281 | 26 of 30 | 0 | 4 | 0 of 60 |
| `acceptance` (read once) | document gate alone | 29 of 30 | 0 | 1 | 5 of 60 |
| **`acceptance`** | **the gate and 0.281** | **24 of 30** | **0** | **6** | **0 of 60** |

- 14 invented documents, 84 sections. Each set has 30 questions a document answers and 60 ordinary
  ones, at least a third of them sharing a word with a document. They share no question.
- **How the limit was chosen:** the largest distance of a right answer in `calibration` with at most
  1 intruder at or under it: 0.2809, set as 0.281. The nearest intruder was at 0.297 in
  `calibration` («¿qué se le echa a una ensalada de papas?») and at 0.335 in `acceptance`.
- **What it leaves out:** the 6 questions not found in `acceptance` lie between 0.286 and 0.322
  (one, on the triglycerides, does not pass the gate). They become ordinary conversation; asked with
  «según mis documentos» they are found as today.

## The wait it adds

| Case | Time |
|---|---|
| The question's embedding and the search, model loaded (180 questions) | p50 39 ms, p95 46 ms |
| The embedding between two answers of `qwen2.5:3b`, both loaded (6 runs) | 30 to 67 ms |
| The first question after the embedding model left the memory | about 2.6 s |

Only a question that would be ordinary conversation pays it, and only with the switch on.

## Limits

- The documents and questions are invented and few. A household with many more documents has more
  sections near any question, so more intruders are possible than here.
- The questions were written, not transcribed: a word the speech-to-text mishears moves the distance.
- **Repeated the same day**, after the final review made only the document of the nearest section able
  to answer: the same limit and the same counts in both sets (wait p50 43 ms, p95 59 ms). No question,
  document or limit was changed.
- A first run was discarded: the bench had written its files with Windows line ends and the loader
  refused 11 of the 14. Its figures were not used, no question or document was changed after it, and
  the bench now stops when a document is refused.

To repeat it: `uv run python scripts/uncued_bench.py --out bench.json`, with Ollama up and nothing
else running.
