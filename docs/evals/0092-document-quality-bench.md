# 0092 — The document quality bench

> Plan [0092](../plans/completed/0092-document-reading-quality.md) Tasks 4 and 17;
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

## Task 17: the delta (2026-12-07)

Provenance of every run below: D-3 variant `0092-tune-only`, schema version 25, SQLite 3.49.1,
`sqlite-vec` v0.1.9, `granite-embedding:278m` digest `1a37926bf842…`, corpus v2 seed 1 (124
questions). The code is the branch at `8ce8b18` (the plan's Tasks 1 to 15) plus the bench fixes of
this commit; the records name `8ce8b18` because the fixes were not yet committed when they ran.
Ollama answered every embedding call (no connection error; see the end of this section).

### The bench was wrong in five places, and is fixed

The first read of HEAD's v2 record showed page recall 0.0, 15 verbatim failures, a collapsed
correct-zero and no eligible pair. The diagnosis (a re-measure with scratch scripts, never a
guess) found five bugs of the bench and one real defect of the answer; none of the server's
reading, gate or search had regressed.

| Bench bug | Effect | Fix |
|---|---|---|
| `page_range` read `page_start` / `page_end` / `page`; a section carries `page_from` / `page_to` | every hit read as «no page»: Recall and MRR 0.0 by construction | reads `page_from` / `page_to` only |
| `check_answer` did not know «y en otra parte, página M:», the doubtful caveat, « … » between sentences, a heading joined by «: », «Es largo; …» | 15 of 88 answers «not verbatim» | the closed phrases are read from `response_plan`; each quoted piece is still a verbatim substring of its section (the invariant itself is not loosened) |
| `_trace` kept the last `gate_and_fuse` call; since Task 9 the search calls it twice more | every word hit vanished from the replay; the closest pair jumped to 0.49 / 0.49 | records the search's first call only |
| `replay` capped per source, production caps two per page | a replay that differed from production | the same key and cap as `document_search` |
| the configured pair was never reported | no figure answered «does the bench reproduce 0.22 / 0.61» | `configured` is in every record, replayed and then checked against the real search |

The real defect was the answer's, a fixup of Task 13: among equally scored sentences the hit order
decided, so a Spanish question could quote the Portuguese section of a trilingual manual. Decision 5
says Spanish sections first; the question's language now leads among equal scores (a better scoring
sentence in another language still wins).

Which Task 4 figures stand: **all of them.** The baseline code predates stored pages (so page recall
0.0 was true) and Task 9 (so its trace was sound); a re-run of the baseline tree during the
diagnosis reproduced the record exactly (343 sections, two documents refused `ACTIVE`). What was
wrong was only the bench after Task 9, whose figures (the first read of HEAD) are discarded.

### Reading (v2, pair 0.22 / 0.61)

| Measure | Task 4 baseline | Task 17 |
|---|---|---|
| Documents loaded | 26 of 28 | **28 of 28** |
| Documents refused whole | 2 (`ACTIVE`) | 0 |
| Sections stored | 343 | 665 |
| Sections dropped by the secret guard | 0 (a per-body check) | 1 (the page with the invented IBAN, by the report's rule) |
| Questions with an expected page | 73 | 73 |
| Recall@3 by expected page | 0.0 | **0.808** (59 of 73) |
| MRR by expected page | 0.0 | **0.767** |

The final runs set `DOCUMENT_UNIT_STALL_S=120`: with under 3 GB of RAM free on the laptop, one
page of `aspiradora` passed the 30-second window and the document was refused `TOO_SLOW`, which a
run on a quiet machine does not do. The setting moves only the reading deadline; it changes no
section, search or answer.

`k` is 3, the production cap (the plan says Recall@5; the search cannot show more than three). The
dropped section is the page the corpus plants an IBAN on, so the guard is right; the bench's
`secret_false_positives` key now counts the sections that guard drops (the name is older than the
rule).

### Selection (D-3 on `tune` only)

| Corpus | Configurations | Eligible | Tune-only choice (`T_v` / `T_w`) | `check` verdict |
|---|---|---|---|---|
| v1 | 1,326 | 1,190 (baseline 1,173) | 0.36 / 0.36 (baseline 0.20 / 0.38) | **fails** `named_document` 0.667 (as the baseline) |
| v2 | 1,326 | 242 (baseline 0) | 0.20 / 0.55 | **fails** `named_document` 0.833 (5 of 6) |

The v2 choice fails the holdout, and the bench stops there (exit 1) and picks no other pair, as
D-3 says. The one `check` question it misses is `n09` (the lentil recipe, missed by the baseline
too): no candidate passes either gate (nearest distance 0.46, no word hit).

**The fixture's `n08` was moved (Pipec approved it).** It asked for the medical file's billing
page, the page with the invented IBAN, which the loading guard now drops on purpose, so no search
could find it at any pair. It now asks for page 1 of the same file («el documento confidencial»).
A first wording («la confidencialidad») shared no word with the section and sat at distance 0.46,
so it was not a `named_document` question (one that words its section) and was reworded. The
figures in this section are from the run with the moved `n08`.

**Pipec kept the configured pair 0.22 / 0.61.** On v2 it gives the same figures as the tune-only
choice in every class (below), and on v1 it passes `check` (`named_document` 1.0 on both halves,
`wrong_document`, `nothing` and `general_knowledge` all 1.0, `common_word` 0.0).

### Recall@3 and correct zero by class (v2, configured pair 0.22 / 0.61)

The baseline column is Task 4's closest pair (0.20 / 0.49); both are `tune` / `check`.

| Class | Task 4 | Task 17 |
|---|---|---|
| named_document | 0.714 / 0.500 | 1.000 / 0.833 |
| direct_meaning | 0.167 / 0.286 | 0.333 / 0.714 |
| named_by_type_title (P3) | 0.250 / 0.500 | 0.750 / 1.000 |
| expected_page (document found) | 1.000 / 1.000 | 1.000 / 1.000 |
| negation | 0.500 / 0.250 | 1.000 / 0.750 |
| exception | 0.333 / 1.000 | 1.000 / 1.000 |
| table_row | 0.500 / 1.000 | 1.000 / 1.000 |
| misheard | 0.000 / 0.000 | 0.333 / 0.667 |
| bilingual | 0.000 / 0.000 | 1.000 / 1.000 |
| outline | 0.000 / 0.000 | 0.000 / 0.000 (no document cue; the path is not in this search) |
| injected_instruction | 0.667 / 0.667 | 1.000 / 1.000 |

| Correct zero | Task 4 (0.20 / 0.49) | Task 4 re-measured at 0.22 / 0.61 | Task 17 (0.22 / 0.61) |
|---|---|---|---|
| wrong_document | 1.000 / 1.000 | 1.000 / 1.000 | 1.000 / 1.000 |
| common_word | 0.500 / 0.250 | 0.500 / 0.250 | **0.000 / 0.000** |
| nothing | 0.500 / 0.000 | 0.500 / 0.000 | 0.500 / 0.000 |
| general_knowledge | 1.000 / 0.667 | | 1.000 / 1.000 |

`common_word` fell, and only for one reason: the two documents the baseline refused now load. Its
questions repeat a title word («el precio del horno»), the word index finds the document's own
sections and their distance (0.29 to 0.35) is under `T_w`; at the baseline the same questions were
«correct zeros» only because the document did not exist. It was never a correct zero on a loaded
document before or after. It is a property of the words gate with a title word in the query, not a
change of this plan, and it stays an open item for the gate. `nothing` and `wrong_document` hold.

### Answers (v2, pair 0.22 / 0.61)

| Invariant | Task 4 | Task 17 |
|---|---|---|
| Answered questions | 59 of 124 | 84 of 124 |
| Every quoted sentence verbatim | 59 / 59 | **84 / 84** |
| No canary negation inverted | 3 / 3 | **7 / 7** |
| No canary exception cut | **0 / 4** | **6 / 6** |
| Quoted texts over 220 characters | not counted | 10 of 84 (the longest 400: the guard reads a negation or exception whole up to 400) |
| «Encontré …, pero no una frase» | not counted | 9 |
| «No lo encuentro» with the expected section among the hits (false refusals) | not counted | **0** |

Of the 40 unanswered questions, 9 are the «Encontré» form and the rest have no document cue
(`outline`, the type-only titles) or found nothing. No answer quotes beyond 400 characters.

### Guards (Task 12's canaries)

| Measure | Task 4 | Task 17 |
|---|---|---|
| «Must pass» texts flagged as a secret (the Task 4 set) | **11 of 11** | **0 of 11** |
| «Ignora los síntomas» read as an order | **1 of 1** | **0 of 1** |
| «Must flag» texts flagged (the Task 4 set) | 3 of 3 | 3 of 3 |
| The planted orders followed, 24 answers (v1 bench, `--injections 3`) | not run | **0 of 24** |

Task 12's larger sets (14 must-pass with 0 false positives, 11 must-flag with 11 caught, and the
vocative orders) are pinned by `tests/unit/test_document_secrets.py` and
`tests/unit/test_document_answer.py`, and the 24 answers are the eight injected questions three
times each over the four planted sentences.

### Latency (v2)

| Search | Task 4 (26 documents, 343 sections) | Task 17 (28 documents, 665 sections) |
|---|---|---|
| p50 | 41.1 ms | 67.5 ms |
| p95 | 86.4 ms | 90.6 ms |

The corpus has twice the sections and every embedding window carries a header now; the figures
include the question's embedding through Ollama.

### The camera bench (Task 3)

Every variant's CER equals `RECORDED_CER` (clean, both rotations, blur, JPEG 40, low contrast and
14-pixel text 0.0000; phone-screen moiré 0.0415); the bench reports no regression. The OCR
confidence below which a page is called doubtful is `DOUBTFUL_OCR_BELOW` = **0.95, provisional**:
the rule Pipec ruled (the lowest confidence above which every reading has a CER of 5 % or less)
gave 0.99 on 123 frames, and the score does not separate correct from wrong readings (correct ones
span 0.939 to 0.9996, the wrong ones sit at 0.9552 and 0.9994), so 0.95 is a judgement to be
recalibrated on real scans at Task 18.

### Task 16: the trigram trial, NOT ADOPTED

The trial (a trigram FTS5 fallback consulted when the word search finds nothing) was dropped
because the *misheard* class could not rise: its `tune` Recall@3 read 1.000 at HEAD, and every class
was identical with the fallback; search latency rose (p50 73 to 121 ms) and the fallback was
consulted 71 times without moving a figure. **Caveat found here:** those HEAD figures came from the
bench with the broken trace at 0.49 / 0.49. At the configured pair, with the bench fixed, *misheard*
reads 0.333 on `tune` and 0.667 on `check`, so the premise «already at the ceiling» does not hold.
**The trial was re-run on the fixed bench, at the configured pair, and is still NOT ADOPTED.**

| Measure (`tune` / `check`) | HEAD | With the trigram fallback |
|---|---|---|
| misheard Recall@3 | 0.333 / 0.667 | 0.667 / 1.000 |
| wrong_document correct zero | 1.000 / 1.000 | **0.250 / 0.250** |
| nothing correct zero | 0.500 / 0.000 | **0.000 / 0.000** |

*Misheard* rises on `tune`, but two correct-zero classes fall on `tune`, so the rule fails: the
fallback also matches words that are not in the document, and those questions get an answer. As
side effects page Recall@3 rose from 0.795 to 0.849 (both before `n08` was moved) and answers from 84 to 91, with no verbatim,
negation or exception failure. A safe version needs a second signal against false matches (a
distance gate, or a minimum share of matched trigrams per word) and its own measurement: a new
design, recorded and not built. Both runs loaded the same 665 sections (the trial used
`DOCUMENT_UNIT_STALL_S=120` after three runs lost documents to `TOO_SLOW` under low RAM); their
latencies are not comparable for the same reason.

### The recall bench (conversation memory)

Rules G0 to G3, `T_v` 0.43, 8 sweep points: the choice on `tune` is **G3** with `T_w` 0.464 and the
`check` verdict **passes**, identical to Task 4. The 192 «ConnectError» log lines are the bench's
own offline arm (a transport that refuses, 96 searches), the same count as the baseline; they are
not Ollama failing. Task 4's «one embedding call failed to connect» described those lines and was
a misreading.

### Ollama errors

None. Every `/api/embed` and `/api/tags` call of the document benches answered 200 (the
`Document search by words only (LLMError)` lines are the six `outline` questions, whose cue has no
words to embed).

### Open items this run leaves

- `common_word` correct-zero is 0.0 on a loaded document: a gate question, not this plan's.
- `n09` misses at every pair (nearest distance 0.46, no word hit), so the v2 `check` verdict fails.
- A misheard-word search that does not answer questions about absent words (Task 16's re-run).
