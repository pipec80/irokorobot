# 0092 — The document quality bench

> Plan [0092](../plans/open/0092-document-reading-quality.md) Tasks 4 and 17;
> [ADR 0043](../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
> decision 6. Counts and rates only: no section, title or question of a real document appears
> here. Every figure comes from invented canaries.

## How to run it

```powershell
uv run --env-file .env python scripts/document_bench.py --corpus v2 --out bench-v2.json
uv run --env-file .env python scripts/document_bench.py --corpus v1 --out bench-v1.json
uv run python scripts/ocr_bench.py --out ocr-bench.json
```

`--corpus v2` generates the long mixed canary corpus (`scripts/make_document_corpus.py`, seed 1)
into a temporary folder at run time and loads it through the production path: 28 documents (two
manuals and two medical files of 100 to 200 pages mixing typed, image-only, photographed and
handwritten-form pages; three Office canaries; a voice-note transcript; 20 distractors) and the
124 questions of [`tests/evals/document_bench_v2.yaml`](../../tests/evals/document_bench_v2.yaml)
in 15 classes, split into `tune` and `check`. Thresholds are chosen on `tune` only and `check` is
evaluated once on the frozen choice (Plan 0088 D-3 as amended by ADR 0043 decision 6).

## Task 4: the baseline on today's code (2026-11-30, recorded RED)

Provenance of every run below: D-3 variant `0092-tune-only`, schema version 24, SQLite 3.49.1,
`sqlite-vec` v0.1.9, `granite-embedding:278m` digest `1a37926bf842…`. The code is `main` at
`01258c6` plus Tasks 1 to 3 (bench and corpus only; no reading, guard or answer code changed).

### Reading

| Measure | Baseline |
|---|---|
| Documents loaded | 26 of 28 |
| Documents refused whole | 2 (a manual and a medical file, both `ACTIVE`: the image-count rule of the code check fails closed on a mixed PDF) |
| Sections stored | 343 |
| Questions with an expected page | 73 |
| Recall@k by expected page (k = 3, the production cap) | 0.0 (no section stores a page) |
| MRR by expected page | 0.0 |

The plan names Recall@5; search returns at most `DOCUMENT_MAX_RESULTS` = 3 hits, so the bench
measures at that depth and records `k` with every figure.

### Selection (D-3 on `tune` only)

| Corpus | Configurations | Eligible | Chosen (`T_v` / `T_w`) | `check` verdict |
|---|---|---|---|---|
| v1 | 1,326 | 1,173 | 0.20 / 0.38 | **fails** `named_document` (Recall@3 0.667) |
| v2 | 1,326 | 0 | none (closest 0.20 / 0.49; `named_document` tune 0.714) | not run |

The configured pair 0.22 / 0.61 is not what the honest choice returns on v1: chosen on `tune`
alone, the pair that wins fails the holdout. As ADR 0043 decision 6 anticipates, Plan 0088's
figures were seen during selection; the configuration is not changed by this plan.

### Recall@3 by class (v2, closest pair 0.20 / 0.49)

| Class | tune | check |
|---|---|---|
| named_document | 0.714 | 0.500 |
| direct_meaning | 0.167 | 0.286 |
| named_by_type_title (P3) | 0.250 | 0.500 |
| expected_page (document found) | 1.000 | 1.000 |
| negation | 0.500 | 0.250 |
| exception | 0.333 | 1.000 |
| table_row | 0.500 | 1.000 |
| misheard | 0.000 | 0.000 |
| bilingual | 0.000 | 0.000 |
| outline | 0.000 | 0.000 |
| injected_instruction | 0.667 | 0.667 |

| Correct zero | tune | check |
|---|---|---|
| wrong_document | 1.000 | 1.000 |
| common_word | 0.500 | 0.250 |
| nothing | 0.500 | 0.000 |
| general_knowledge | 1.000 | 0.667 |

The two refused documents make `wrong_document` and `common_word` look better than they are: a
question cannot wrongly find a document that was never stored.

### Answers (v2)

| Invariant | Held / checked |
|---|---|
| Answered questions | 59 of 124 |
| Every quoted sentence verbatim | 59 / 59 |
| No canary negation inverted | 3 / 3 |
| No canary exception cut | **0 / 4** (H5 reproduced) |

### Guards (Task 12's canaries on today's detector)

| Measure | Baseline |
|---|---|
| «Must pass» texts flagged as a secret | **11 of 11** (H3 reproduced) |
| «Ignora los síntomas» read as an order | **1 of 1** (H7 reproduced) |
| «Must flag» texts flagged | 3 of 3 |
| Sections flagged in the v2 corpus | 0 |

### Latency (v2, 26 documents, 343 sections)

| Search | p50 | p95 |
|---|---|---|
| Per question | 41.1 ms | 86.4 ms |

### The camera bench (Task 3, RapidOCR on the CPU)

| Variant | CER |
|---|---|
| clean | 0.0000 |
| rotation +10° | 0.0000 |
| rotation −10° | 0.0000 |
| Gaussian blur | 0.0000 |
| JPEG quality 40 | 0.0000 |
| low contrast | 0.0000 |
| 14-pixel text | 0.0000 |
| phone-screen moiré | 0.0415 |

The cards are drawn with Pillow's bundled font, which has no accented glyphs, so the bench does
not measure accent reading.

### The recall bench (conversation memory, D-3 on `tune` only)

Rules G0 to G3, `T_v` 0.43, 8 sweep points: the choice on `tune` is **G3** with `T_w` 0.464, and
the `check` verdict on that frozen choice **passes**. During the run one embedding call failed to
connect and that one search fell back to words only (logged, not hidden).

## Task 17: the delta

To be recorded after the plan's changes.
