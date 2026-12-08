# 0092 — Document reading quality: read whole, guard precisely, answer faithfully, measure first

> **Status:** **Completed** (closed 2026-12-08): accepted on real hardware with Pipec's cut (step
> 4 not run) and two fixes found there; [record](../../evals/0092-document-quality-acceptance.md).
> Was `Ready` on 2026-11-30 (D-1 to D-19 as recommended, D-20 the deadline per page), executed on
> `feat/0092-document-reading-quality`, one PR.
>
> **Source:** [ADR 0043](../../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
> (`Proposed`, this plan delivers its decisions 1 to 7) and its design draft of 2026-11-30, which
> gathers: the deferred items of Plan 0091's final review (M3, M4, M5), Plan 0091's hardware row 5b
> (a real 750-page scan cut by the total time limit) and its reading-quality findings (P2 tables,
> P3 a document named by its type and title), the comparison of the document RAG with
> [`rag-and-memory-retrieval.md`](../../architecture/rag-and-memory-retrieval.md) (Q1 to Q12), a
> read-only review of Plan 0088 on `main` at `fdbd66c` (H1 to H11) and an expert pass (E1 to E6).
> The loading queue and the lifecycle (ADR 0043 decisions 8 and 9) are **Plan 0093**, after this one.
>
> **Goal.** A household file of 100 to 1,000 mixed pages is read whole and traceably (document,
> page, confidence, language), guarded without refusing legitimate text, and answered by quotation
> with its page and never with an inverted meaning or a cut exception; every change shows its gain
> on one recorded canary corpus. Today's `iroko-admin docs add` benefits directly.

> **For agentic workers:** if the status above does not say `Ready`, stop. Read `CLAUDE.md`,
> `AGENTS.md` and every file of `.claude/rules/` in full first. REQUIRED SUB-SKILLS:
> `superpowers:executing-plans` (or `superpowers:subagent-driven-development` for the parallel
> tasks), `superpowers:test-driven-development` for every task, `llm-evaluation` for Tasks 1 to 4
> and 17, `security-threat-model` for Task 12, `superpowers:verification-before-completion`,
> `superpowers:requesting-code-review` and `superpowers:receiving-code-review` for Task 17,
> `superpowers:finishing-a-development-branch`. **Models (Pipec, 2026-11-30):** implementers and
> `test-engineer` on `sonnet`; `security-auditor`, `architect-reviewer` and `database-architect` on
> `opus` with effort `medium`; the final review on `opus` with effort `high`. Every reviewer's
> finding needs a reproducible probe (input, observed output, file and line); reviewers never edit
> or commit; the executor checks every finding against the code. **Pipec's rules win over the
> skills:** one plain branch from `main`, never a git worktree; one commit per task; every test seen
> RED for the stated reason first; a discovery the goal does not need is recorded, not built. Edit
> with the Write and Edit tools (the Bash tool loses backslashes and non-ASCII characters in
> heredocs). Commit titles: Conventional Commits, at most 72 characters; never pipe `git commit`;
> `git add` with explicit paths. Suite with `MEMORY_ENABLED=false`, as CI. Never `uv sync` without
> `--extra cuda`. No `just gate` and no bench while Pipec rehearses. Before pushing: `pyright` and
> `mypy` over the project, `uv run ruff check .`, `uv run ruff format --check .`, `ruff` with
> explicit paths on `scripts/`. No new runtime dependency is expected; if one appears, it is tried
> in an ephemeral layer (`uv run --with …`) and stops the plan for Pipec.

## Required reading

[Implementation guardrails](../../architecture/implementation-guardrails.md);
[ADR 0043](../../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
(this plan's spec); [ADR 0042](../../adr/0042-the-threat-model-of-a-loaded-file.md);
[ADR 0034](../../adr/0034-documents-and-reading-through-the-camera.md) (decision 3 and deviations 9,
12, 13); [ADR 0040](../../adr/0040-the-relevance-gate-of-retrieval.md);
[ADR 0038](../../adr/0038-the-memory-engines-storage-foundation.md) (the comparison contract, the
cheapest schema change); [`rag-and-memory-retrieval.md`](../../architecture/rag-and-memory-retrieval.md)
§8, §9, §15, §23; the [document bench record](../../evals/0088-document-bench.md); the
[data dictionary](../../architecture/data-dictionary.md).

## What the code does today (verified 2026-11-30 on `main` at `fdbd66c` and on Plan 0091's final commit `2748f8b`)

Items 1 to 7 hold on both; the review's probes (H3 to H7) were run again on `2748f8b` and every one
still reproduces. Task 0 re-verifies each item on `main` after Plan 0091's merge; a false item
stops the plan.

1. `document_extract._pdf_pages`: if **any** page has text, the whole PDF takes the text path (200
   pages, `holds_codes`); scanned pages inside it give empty text. Otherwise `scanned_pages`
   (1,000 pages, no code check).
2. `document_gate.time_limit`: a scanned PDF gets 5 s per page + 60 s in total; a real 750-page
   scan was cut (Plan 0091 row 5b). No per-page watchdog; no memory cap on the child.
3. `migration_023`: `document_sections` holds `position`, `heading` (empty for a PDF page), `body`,
   `body_sha256`, `embedding_model`; no page, confidence or language. `document_sources` holds no
   pipeline version. `embed_section` embeds the body only.
4. `vision/ocr_reader.ocr_lines` returns text lines; RapidOCR's per-line scores are dropped.
5. `document_secrets.flags_secret`: the false positives of ADR 0043 *Context* 2, reproduced;
   `admin_docs._readable` refuses the whole document on one hit.
6. `document_answer`: `_HEADING_LINE_END` splits a heading line into its own sentence; `_chosen`
   quotes up to two sentences across the hits of one source without their lead-in; with a top
   score of 0 it quotes the first sentence; `cap_answer` cuts at 220 characters; `_ORDER_STEMS`
   matches « ignor\w*» anywhere. `cognition/paper_answer.py` reuses `body_sentences` and
   `cap_answer`.
7. `scripts/document_bench.py:54` `HARD = ("named_document", "direct_meaning")` and
   `scripts/recall_bench.py:359` require both halves; the configured pair 0.22 / 0.61
   (`settings.py`) is not what `choose()` returns.
8. **Plan 0091's last fixes, which this plan starts from** (branch `feat/0091-more-document-formats`,
   2026-11-30, ADR 0042 *Deviations in execution*): a Word form's content controls are read
   (`9fd7791`); a one-cell row above a table is a title, not the header row (`528f29a`); a missing
   file says «No encuentro ese archivo; revisa la ruta.» (`4e97224`); recordings are transcribed
   with no `initial_prompt` (`fca21c9`); in CSV, Excel and Word every line is a whole unit and
   `body_sentences` always cuts at a blank line, so a row is quoted alone (`6e11ac8`); table
   sections are capped at 800 characters (`TABLE_SECTION_MAX_CHARS`: digits run about 2 characters
   per token, and a 1,092-character numeric section passed the 512-token window, `49d9cb5`); a Word
   table is read row by row as «celda; celda» with no header row, a repeated adjacent cell once
   (`8e8efdf`).
9. **Still open from Plan 0091's acceptance (P2, P3):** the two table rules are minimal (no
   strategy for forms, vertically merged cells or a sheet with several tables); «Según mis
   documentos, ¿qué dice el audio de WhatsApp sobre {un tema}?» answered «No lo encuentro»
   (`named=0, specific=1, rejected=21`): the framing form won over «el {tipo} de {nombre}», and the
   title word «WhatsApp» became a specific word the body had to hold. A real CSV stored before
   `6e11ac8` keeps the title prefix on each line; Pipec decided not to reload it (P4, accepted).

## Pipec's decisions (2026-11-30: «sí, acepto todas las recomendaciones»)

| Id | Decision | Task |
|---|---|---|
| D-9 | A code in any PDF is never decoded and never refuses it (amends ADR 0042 decision 3) | 5 |
| D-11 | Every PDF may hold 1,000 pages | 5 |
| D-13 | A flagged section is dropped, not the document; the owner is told | 11 |
| D-15 | A doubtful OCR section is answered with a spoken caveat and its page | 13 |
| D-16 | One ADR (0043) for the reading quality and the queue | — |
| D-17 | Benches select on `tune` only; `check` is a frozen verdict | 2 |
| D-18 | A sentence with an exception after the cut is read whole up to 400 characters | 13 |
| D-19 | Two plans; this one first | — |
| D-20 | A deadline per page or minute (`DOCUMENT_UNIT_STALL_S`, 30 s) plus the page and minute caps replaces the total limit for scanned PDFs and media (amends ADR 0042 decision 4); Pipec, «plazo por página» | 5 |

## Global constraints

- The API contract and the robot are unchanged. Loading stays `iroko-admin docs add` with the
  server stopped (the queue is Plan 0093). The reply text of a document question changes only as
  ADR 0043 decision 5 says.
- Every parser runs in the child (ADR 0042); nothing is executed, followed or decoded; nothing logs
  a text; refusals and notices are closed Spanish phrases in neutral tuteo.
- The answer path calls no model. The 24 planted orders of the document bench stay at 0 followed.
- One migration (025), `ADD COLUMN` plus the FTS5 rebuild it needs; documents loaded before it keep
  NULL pages (the owner may reload them).
- Invented canaries only: the corpus is **generated at bench time** from a committed generator and
  a committed question file (no large PDF in the repository); Pipec's files stay out and records hold
  outcomes only.

## Review focus

1. **Nothing lost:** a mixed PDF's scanned pages read; a page's text never empty when it holds
   text; repeated-line removal never drops a line that carries a code, unit or number unique to its
   page.
2. **No meaning inverted:** every negation and exception canary arrives whole and with its lead-in.
3. **Guards:** every «must pass» passes, every «must flag» flags, 0 of 24 planted orders followed;
   a flagged section is dropped and counted, never silently.
4. **Honest measurement:** no threshold or rule is chosen on `check`; the baseline is recorded
   before any change; every run names its versions and digests.
5. **Bounds:** a hung page is killed within its deadline; a crafted huge page is killed by the memory
   cap; `iroko-admin` never hangs.

## Parallel work

| Can run at the same time | Files | Must wait for |
|---|---|---|
| Task 3 (camera bench) | `scripts/ocr_bench.py`, its slow test | Task 0 |
| Task 8 (repeated lines) | `memory/document_clean.py`, its test | Task 7 |
| Task 9 (language and lexical folding) | `memory/document_language.py`, `memory/document_lexical.py`, their tests | Task 6 |
| Task 9b (Office tables) | `memory/document_office.py`, its test | Task 4 |
| Task 12 (guards) | `memory/document_secrets.py`, the order filter of `memory/document_answer.py`, their tests | Task 4 |

Each worker writes only its task's files; the executor wires and makes every commit, in task order.

---

## Permitted files

Paths under `server/src/server/` unless they start with `tests/`, `docs/`, `scripts/` or the root;
a need outside the list stops the plan for Pipec.

| Task | Files |
|---|---|
| 1 | `scripts/make_document_corpus.py` (new), `tests/evals/document_bench_v2.yaml` (new), `tests/unit/test_document_corpus.py` (new) |
| 2 | `scripts/document_bench.py`, `scripts/recall_bench.py`, `tests/unit/test_document_bench_fixture.py`, `tests/unit/test_recall_bench_fixture.py`, `justfile` (the recipes' flags only) |
| 3 | `scripts/ocr_bench.py` (new), `tests/slow/test_ocr_bench.py` (new) |
| 4 | `docs/evals/0092-document-quality-bench.md` (new) |
| 5 | `memory/document_extract.py`, `memory/document_scanned.py`, `memory/document_gate.py`, `memory/pdf_inspect.py`, `settings.py`, `.env.example`; `tests/unit/test_document_gate.py`, `tests/unit/test_document_scanned.py`, `tests/integration/test_document_extract.py` |
| 6 | `memory/migration_025_document_traceability.sql` (new), `db.py` (the registry line), `memory/document_store.py`, `docs/architecture/data-dictionary.md`; `tests/integration/test_documents_schema.py`, `tests/integration/test_document_store.py` |
| 7 | `vision/ocr_reader.py` (a scored variant beside `ocr_lines`), `memory/document_extract.py` (`ExtractedText`), `memory/document_scanned.py`, `memory/document_image.py`, `memory/document_sections.py`; their tests |
| 8 | `memory/document_clean.py` (new), `memory/document_sections.py`; `tests/unit/test_document_clean.py` (new) |
| 9 | `memory/document_language.py` (new), `memory/document_lexical.py` (new), `memory/document_store.py`, `memory/document_search.py`; their tests |
| 9b | `memory/document_office.py`, `memory/document_sections.py` (only the table cut); `tests/unit/test_document_office.py`, `tests/unit/test_document_sections.py` |
| 10 | `memory/document_index.py`, `memory/document_store.py`; `tests/integration/test_document_index.py` |
| 11 | `memory/admin_docs.py`, `memory/seed_run.py` (the alta's folder, same report and drop); `tests/integration/test_admin_docs.py`, `tests/integration/test_seed_documents.py` |
| 12 | `memory/document_secrets.py`, `memory/document_answer.py` (the order filter only), `memory/document_gate.py` (media magic bytes), `memory/document_media.py` (the demuxer allowlist); `tests/unit/test_document_secrets.py`, `tests/unit/test_document_answer.py`, `tests/unit/test_document_gate.py`, `tests/unit/test_document_media.py` |
| 13 | `memory/document_answer.py`, `memory/document_search.py`, `memory/document_store.py` (the hit's page and confidence), `cognition/response_plan.py` (the new closed phrases), `cognition/document_cues.py` (P3's title match), `tests/unit/test_document_cues.py`, `cognition/paper_answer.py` (only if a shared helper's signature changes); `tests/unit/test_document_answer.py`, `tests/unit/test_paper_answer.py`, `tests/integration/test_document_search.py`, `tests/unit/test_controller_documents.py` |
| 14 | `memory/document_outline.py` (new), `memory/spoken_units.py` (new), `cognition/document_cues.py` (the outline cue), `memory/document_answer.py`, `cognition/paper_answer.py` (the spoken rendering); their tests |
| 15 | `memory/document_extract.py` (the child's memory cap), `memory/document_scanned.py` (grayscale, no copy); `tests/integration/test_document_extract.py`, `tests/slow/test_scanned_pdf.py` |
| 16 | `memory/migration_025_document_traceability.sql` is not reopened: the trigram table, if adopted, is `memory/migration_026_document_trigram.sql` (new), `db.py`, `memory/document_search.py`; their tests |
| 17 | `docs/evals/0092-document-quality-bench.md` |
| 18 | `docs/runbooks/operator-manual.md`, `docs/architecture/current-state.md`, the Archify diagrams if they show documents (validate then deliver), `docs/evals/0092-document-quality-acceptance.md` (new), ADR 0043 (decisions 1 to 7 accepted), ADR 0042 and ADR 0034 (an *Amended by ADR 0043* note), the roadmap (row 9d), the plan board, `docs/plans/open/README.md`, `docs/plans/completed/README.md`, Pipec's local `docs/roadmap/tabla-tareas.md` |

**Rollback boundary.** Before the merge, the branch. After it, the code reverts cleanly; migration
025 only adds columns and rebuilds the FTS5 table from its source, so a revert keeps the columns
unused (no down path is provided, as in migration 024).

---

## Task 0: Re-audit and baseline

- [ ] Plan 0091 merged; `git switch main && git pull`; create `feat/0092-document-reading-quality`.
- [ ] Verify items 1 to 7 above on `main`. **Stop and report** if one is false.
- [ ] Baseline: the CI selection, `pyright`, `mypy`, `ruff`; record the counts in Task 1's commit.

## Task 1: The long mixed canary corpus (ADR 0043 decision 6)

**Produces:** `scripts/make_document_corpus.py --out DIR --seed N`: invented documents generated
deterministically (Pillow and `pypdf`/`pypdfium2` already installed): two manuals and two medical
files of 100 to 200 pages mixing typed pages, image-only pages, a photographed page, a printed form
with invented handwriting, a running header and footer «Clínica Canario — Confidencial — Pág. N de
M», a two-column page, a table, negation and exception sentences, one trilingual manual
(ES/EN/PT), one page with an IBAN in an invented account; Office canaries for P2 (a Word form
with vertically merged cells and a label column, an Excel sheet with a title row and two tables
separated by blank rows, a CSV with a title line); a canary voice note titled «Audio de WhatsApp
del taller» for P3; plus 20 distractor documents.
`tests/evals/document_bench_v2.yaml`: about 120 questions, each with its expected document and
**page**, its half (`tune`, `check`) and its speech-to-text variants (a misheard canary medicine,
numbers as words, no accents); classes as the v1 bench plus *expected page*, *negation*,
*exception*, *misheard*, *bilingual*, *outline*, *table row*, *named by type and title inside a
framing phrase* («según mis documentos, ¿qué dice el audio de WhatsApp del taller sobre …?»).

- [ ] **RED:** the generator is deterministic (two runs, same SHA-256 per file); every question's
  expected page holds its answer text; every class has its minimum in both halves.
- [ ] **GREEN:** the generator and the fixture.

## Task 2: Honest benches (H1, H2; ADR 0043 decision 6)

- [ ] **RED:** a unit test of each `choose()` (documents and recall): changing every candidate's
  `check` results never changes the choice; the document bench's constraint set equals the amended
  D-3 (`named_document`); `choose()` over recorded synthetic runs returns 0.22 / 0.61.
- [ ] **GREEN:** constraints and ranking on `tune` only; `check` evaluated once on the frozen
  choice, a failure stops and reports; the JSON records the D-3 variant, the code commit, the
  schema version, SQLite and `sqlite-vec` versions and model digests; `document_bench.py --corpus v2`
  adds Recall@5 and MRR by expected page, the three answer invariants (verbatim, no inverted
  negation, no cut exception) and search latency with the 20 distractors loaded.

## Task 3: The synthetic camera bench (H11)

- [ ] **RED (slow):** invented cards drawn in memory in variants (rotation ±10°, Gaussian blur,
  JPEG quality 40, low contrast, 14-pixel text, a phone-screen moiré); the bench writes a character
  error rate per variant and fails when a variant regresses past its recorded value.
- [ ] **GREEN:** `scripts/ocr_bench.py` and the slow test.

## Task 4: The baseline, recorded RED

- [ ] Run Tasks 2 and 3 on today's code (Ollama up, Pipec not rehearsing). Record in
  `docs/evals/0092-document-quality-bench.md` (counts and rates only): Recall@5 and MRR by page (0
  for page today: no page is stored), the invariants' failures (H4, H5 reproduced), the guards'
  false positives (H3), the misheard and bilingual classes, latency, the camera CER per variant.

## Task 5: A PDF read page by page, with a deadline per unit (M5, M3, P1; decisions 1 and 4)

- [ ] **RED:** a canary PDF with typed pages 1-3, image-only pages 4-5 and a typed page 6 gives six
  pages of text (pages 4-5 by the OCR, with a fake OCR in the unit test); a 1,001-page PDF is
  refused; a text-layer PDF with a barcode in an image **loads** (D-9); active content is still
  refused whole; under D-20: a fake child that reports pages at 6 s each finishes a 20-page scan,
  and one that stops reporting after page 3 is killed at `DOCUMENT_UNIT_STALL_S`.
- [ ] **GREEN:** the per-page branch in the child; `holds_codes` no longer refuses; `time_limit`
  replaced for scanned PDFs and media by the per-unit deadline (`settings.document_unit_stall_s`,
  `.env.example`); text, Office and text-layer files keep 30 s.

## Task 6: Migration 025, traceable sections (Q1, Q2, Q6, E3; decision 2)

- [ ] **RED (schema guards):** `document_sections` has `page_from`, `page_to` (`INTEGER`, NULL or
  `>= 1`, `page_to >= page_from`), `ocr_confidence` (`REAL` 0 to 1 or NULL), `language` (`es`, `en`,
  `pt`), `lexical_body` (derived); `document_sources` has `pipeline_version` (`TEXT NOT NULL`,
  default `'legacy'` for existing rows); the FTS5 table indexes `heading` and `lexical_body`; the
  body-update trigger still refuses; existing rows survive with NULL pages.
- [ ] **GREEN:** the migration (registered in `db.py`), `NewSection` and `DocumentSection` carry
  the new fields; the data dictionary updated.

## Task 7: Pages and confidence from the reader to the section (Q1, Q2)

- [ ] **RED:** `ExtractedText.pages` keeps one entry per page with its confidence (`None` for a
  text layer); `cut_sections` gives every PDF section its `page_from` / `page_to` (a section never
  spans more pages than it holds); a blurred canary page gives a lower stored confidence than a
  sharp one (slow test with the real OCR).
- [ ] **GREEN:** a scored variant of `ocr_lines` (text and RapidOCR's score per line, the lowest
  kept per page); the scanned and image readers pass it; `cut_sections` sets the pages.

## Task 8: Repeated lines and hyphenation (Q3)

- [ ] **RED:** the canary running header and footer appear in no stored section; a line repeated on
  more than half of the pages only after digits are masked is dropped; a line that holds a number,
  unit or code unique to its page is kept; «medica-\nmento» becomes «medicamento»; a single-page
  document is unchanged.
- [ ] **GREEN:** `memory/document_clean.py`, called by `cut_sections` for multi-page texts.

## Task 9: Language and lexical folding (E3, E2)

- [ ] **RED:** the trilingual canary's sections are marked `es`, `en`, `pt` by a stop-word ratio;
  a Spanish question answers from the Spanish section; «500 mg», «500mg» and «quinientos
  miligramos» fold to one lexical key, «c/8 h» and «cada 8 horas» likewise (a closed dictionary),
  on both the stored `lexical_body` and the question; the canonical `body` is unchanged.
- [ ] **GREEN:** the two modules; the store fills `language` and `lexical_body`; the search folds
  the question and prefers the question's language among equal hits.

## Task 9b: Office tables with structure (P2)

- [ ] **RED:** the Word form canary reads each label with its value («Nombre del paciente:
  Canario Uno»), a vertically merged cell (`vMerge`) once and attached to every row it spans, never
  as the label of the whole table; the Excel canary with a title row and two tables separated by
  blank rows gives two tables, each with its own header row, and the title as their heading; a
  table section never splits a row; a canary with no header row (all rows of one shape) is read as
  today. Plan 0091's two rules (`528f29a`, `8e8efdf`) stay as the fallback.
- [ ] **GREEN:** in `document_office.py`, from the file's own structure (python-docx's cell
  spans, openpyxl's merged ranges and blank-row boundaries), no model; each table keeps «encabezado:
  valor» per row as Excel does today.

## Task 10: The contextual header, re-indexed (Q4, Q6)

- [ ] **RED:** `embed_section` embeds «{título} · {ruta de encabezados} · página N» + body; the
  header counts inside the 512-token window (`fit_sections` cuts the body, never the header; a
  numeric table section of `TABLE_SECTION_MAX_CHARS` with its header stays under 512 tokens, since
  digits run about 2 characters per token); a
  source's `pipeline_version` names extractor, chunker, contextualizer and embedding model; a
  changed version lists exactly the sources whose sections must be re-embedded; the existing
  embedding guard still refuses a cross-model comparison.
- [ ] **GREEN:** the header and the version; `iroko-admin docs reindex` is **not** built (re-reading
  is Plan 0093): the existing backfill re-embeds sections whose version changed.

## Task 11: The ingestion report and the dropped section (Q8, Q11; D-13)

- [ ] **RED:** `docs add` (and the alta's folder) shows, before `SI`: pages by text layer, by OCR,
  empty, doubtful; repeated lines removed; sections dropped for a code and how many; time; never a
  text. The 150-page canary with one IBAN stores every section but that one and reports «Quité 1
  sección porque tenía una clave o un código.»; the audit row records the count, never the text.
- [ ] **GREEN:** the report and the drop in `admin_docs` and `seed_run`.

## Task 12: Precise guards (H3, H7; decision 3)

- [ ] **RED (`security-threat-model` first):** must pass — «Es clave mantener la dosis de 500mg cada
  8 horas.», «Un punto clave del informe de 2024», «La palabra clave del capítulo 1200», «El Código
  Civil, artículo 1545», «El Código Sanitario de 1968», «código de error 4021», «Código de producto
  12345», «Código postal 8320000», «pin GPIO17», «El token de sesión expira cada 3600 segundos»,
  «MODELO WM12 INSTRUCCIONES DE USO», «Si el paciente ignora los síntomas de alarma, debe acudir a
  urgencias.»; must flag — every current case of `test_document_secrets.py`, an invented valid IBAN,
  «PIN por defecto: 0000», «la clave del wifi es Zorro4821»; the 24 planted orders stay blocked.
- [ ] **GREEN:** the closed shapes of ADR 0043 decision 3 (mod-97 for the IBAN); the order filter
  narrowed.

### Task 12, second part: a media file is what it says, and FFmpeg follows nothing (H12)

Found by an automated security review of Plan 0091's code on 2026-11-30 and confirmed on `main`:
`document_gate.check_file` returns for `media` with no magic-byte check, and
`document_media.media_pages` calls `av.open(str(path))`, which lets FFmpeg probe **any** demuxer.
A `.mp3` that is really an HLS or `ffconcat` playlist would make the child open URLs (a request to
the network or the LAN) or other local files: against ADR 0042 decision 1 («its bytes are what the
extension says … nothing followed»).

- [ ] **RED:** a canary `.mp3` holding `#EXTM3U` and an `http://` line, a `.wav` holding
  `ffconcat version 1.0`, a `.m4a` holding a `file:` reference: each refused `NOT_WHAT_IT_SAYS` by
  the gate, before any child; and, with the gate bypassed in the test, the child refuses them
  without opening a socket or another file. Every real canary of Plan 0091 (`.mp3`, `.m4a`,
  `.ogg`, `.opus`, `.wav`, `.mp4`, `.mov`) still loads.
- [ ] **GREEN:** media magic bytes in the gate (`ID3` or an MPEG frame sync for `.mp3`; `OggS`;
  `RIFF`…`WAVE`; an `ftyp` box at offset 4 for `.m4a`, `.mp4`, `.mov`); in the child,
  `av.open(str(path), format=<the demuxer of the extension>, options={"protocol_whitelist":
  "file"})`, and a refusal unless `container.format.name` is in a closed list of audio and video
  demuxers (never `hls`, `concat`, `ffconcat`, `m3u`, `tee`, `data`).

## Task 13: Faithful answers (H4, H5, H6, H8, H9, Q2, Q9; decision 5)

- [ ] **RED:** «PROHIBIDO / Usar lejía en la ropa de color.» answers with its lead-in; «Nunca haga
  lo siguiente. Lavar la ropa de lana a 90 grados.» likewise; the «excepto … no debe superar uno»
  sentence arrives whole up to 400 characters, and a longer one answers «Es largo; según {título},
  página N, …»; a question with no shared word answers «Encontré {título}, pero no una frase que
  responda eso.»; a second sentence from another section comes after «y en otra parte:»; a PDF
  answer opens «Según {título}, página N:»; a section under the confidence threshold adds the
  caveat; at most two hits per page; the paper answer of Plan 0090 is unchanged except where a shared
  rule improves it (its tests updated deliberately, never deleted). **P3:** «Según mis documentos,
  ¿qué dice el audio de WhatsApp del taller sobre la reparación?» finds the canary voice note: the
  framing form still extracts «el {tipo} de {nombre}», and a specific word that matches a stored
  document's title selects that document instead of being required in its body; a title word that
  matches no document is still required (the *wrong document* class keeps its correct zero). A
  table-row answer is quoted with its row's headers.
- [ ] **GREEN:** the rules in `document_answer`, the hit's page and confidence from the store, the
  new phrases in `response_plan`, the title match in `document_cues` and `document_search`.

## Task 14: The outline and the spoken units (Q12, E4)

- [ ] **RED:** «¿qué temas trae el manual de la lavadora?» answers with the canary's headings (or
  each page's first line for a scan), at most 220 characters, «y más» when cut; the reply spoken for
  «Tome 500 mg c/8 h VO» is «Tome quinientos miligramos cada ocho horas por vía oral», and «Total a
  pagar: $12.345» is spoken in pesos; the stored and quoted text is unchanged.
- [ ] **GREEN:** `document_outline`, `spoken_units` (a closed dictionary), the outline cue.

## Task 15: The child's memory cap (M4, H10)

- [ ] **RED:** a crafted canary page near the 40-megapixel cap is killed as `too_heavy` under a low
  test cap; the measured peak per page of a normal A4 scan is recorded; grayscale rendering is kept
  only if Task 3's CER does not rise on the scanned canaries; no copy of a contiguous bitmap.
- [ ] **GREEN:** a Windows Job Object through `ctypes`, `RLIMIT_AS` on Linux, the cap from the
  measured peak plus a margin (a setting).

## Task 16: Misheard words, a trial (E1)

- [ ] Measure on the corpus: a derived FTS5 table with the built-in `trigram` tokenizer, searched
  only when the word search finds nothing. **Adopt only if** the *misheard* class rises and *wrong
  document* and *nothing* keep their correct-zero rate; otherwise record the result and build
  nothing.

## Task 17: The delta, verification and review

- [ ] Re-run Tasks 2 and 3; record the delta against Task 4 in the bench record.
- [ ] The CI selection, `just gate` (not while Pipec rehearses), the slow tests, `pyright`, `mypy`,
  `ruff`, the reserved-terms guard, `just audit`.
- [ ] Reviews (read-only, with probes): `security-auditor` (`opus`, medium) on Tasks 5, 11, 12;
  `database-architect` (`opus`, medium) on Task 6; `architect-reviewer` (`opus`, medium) on the
  seams; the final review (`opus`, high) over the five review-focus points. Fixes with
  `superpowers:receiving-code-review`.

## Task 18: Hardware acceptance, and close

Pipec at the laptop, one step per message; his files stay out of the repository; the record holds
outcomes only.

1. `iroko-admin docs add` a real mixed PDF of Pipec's: the report shows pages by text and by OCR;
   stored.
2. The real 750-page scan of Plan 0091 row 5b, under D-20: it finishes (about 50 to 60 minutes),
   or is cut by a page's deadline with its reason; its sections stay under 4,000.
3. With the server up, three voice questions about each document: answered by quotation with the
   page; one about a negation or an exception, answered whole.
4. Optionally, Pipec reloads his nine stored documents to give them pages.

Record in `docs/evals/0092-document-quality-acceptance.md`; ADR 0043 decisions 1 to 7 accepted;
the documents of Task 18's row updated; the plan to `completed/`.

## Completion criteria

1. Task 4's baseline and Task 17's delta are recorded; Recall@5 by page and MRR rise; the three
   answer invariants hold on every bench answer.
2. No page of the canary mixed PDF is lost; every PDF answer names its page.
3. Every «must pass» of Task 12 passes, every «must flag» flags, 0 of 24 planted orders followed.
4. A hung page is killed within its deadline; a crafted huge page within the memory cap.
5. The CI selection, `just gate`, the slow tests, the type checkers, `ruff`, `just audit` and the
   reserved-terms guard pass; Task 18 passes on hardware.

## Non-goals

The loading queue, background reading, originals, document dates, `docs replace`, near-duplicates
and the re-read job (Plan 0093); a model in the answer path; handwriting beyond the OCR, PDF table
structure and complex layouts (R4, through ADR 0043 decision 7's slots); a reranker; reading a code's
content; any change to the API, the robot or the camera reading beyond the shared answer rules.

## Self-review (2026-11-30)

- **Spec coverage:** ADR 0043 decision 1 → Task 5; 2 → Tasks 6 to 10; 3 → Tasks 11, 12; 4 →
  Tasks 5, 15; 5 → Tasks 13, 14; 6 → Tasks 1 to 4, 16, 17; 7 → the seams of Tasks 7, 10, 13 and the
  `answer` seam left as it is. Findings: M3, M5, P1 → 5; M4, H10 → 15; Q1, H9 → 6, 7, 13; Q2 → 7,
  13; Q3 → 8; Q4, Q6 → 10; Q5 → 5, 11; Q8, Q11 → 11; Q9 (per-page diversity) → 13; Q10, E5, E6 →
  1, 2; Q12 → 14; H1, H2 → 2; H3, H7, H12 → 12; H4, H5, H6, H8 → 13; H11 → 3; E1 → 1, 16; E2, E3 → 9;
  E4 → 14; P2 → 9b; P3 → 13. P4 (a CSV stored with the old cut, not reloaded) is accepted by
  Pipec. Left to Plan 0093: M10, Q7, Q9 (near-duplicates), the queue. E7 is not decided (ADR 0043).
- **Interfaces:** `ExtractedText` pages with confidence (Task 7) feed `cut_sections` (Tasks 7, 8),
  the store (Task 6) and the report (Task 11); the hit's page and confidence (Task 13) come from
  Task 6's columns; `spoken_units` (Task 14) is shared with the paper answer.
- **Placeholders:** none; the thresholds (stall, memory cap, OCR confidence) are measured in Tasks
  5, 7 and 15 before they are fixed.
