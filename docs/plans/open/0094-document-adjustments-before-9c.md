# 0094 — Document adjustments before 9c: links in a PDF, the cue words, loose retrieval, voice-note sections, faster vectors

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`)
> syntax for tracking.

> **Status:** **Implemented** (2026-12-23). Hardware steps 1 and 4 passed; step 2 is repeated and
> step 3 is run in the last sitting of the line, with every other human check (Pipec, 2026-12-23), so
> the plan stays under `open/` until then ([record](../../evals/0094-document-adjustments-acceptance.md)).
> Three tasks were added during the execution and exit criteria 4 and 5 were amended (below).
>
> **Was Ready** (2026-12-15). Written the same day with the writing-plans skill and
> reviewed once against the code by an independent reviewer (its findings are folded in); Pipec
> approved P-1 to P-4 with every recommended option («Sí, apruebo»). Plan 0093 is closed and is not
> reopened: this plan takes eight of its findings and nothing else. Executed on
> `fix/0094-document-adjustments`, one PR.
>
> **Source (the spec):** findings F-5, F-7, F-8, F-9, F-11, F-12, F-17 and F-18 of
> [Plan 0093's hardware record](../../evals/0093-document-queue-acceptance.md) and its
> [measurements](../../evals/0093-document-queue-measurements.md). No new audit.

**Goal:** A real manual with ordinary links loads as it is; «según mi documentación» reaches the
documents; the model never claims a document it did not read nor an action it cannot do; a generic
question does not quote an unrelated document on one shared word; a voice note can be read aloud;
a stored document is searchable by meaning within minutes. Then row **9c** starts.

**Architecture:** Each finding is fixed where its cause lives: the PDF inspector, the closed cue
grammar, the existing model-text claim guard, the document search's word hits, the section cutter
and the re-read rule, the idle background tick. No new module, no migration, no wire change.

**Tech Stack:** Python 3.12, pypdf 7.2, aiosqlite, pytest (markers `unit` / `integration`), `just`.

## Executive summary (for Pipec)

- **Problem.** The 0093 sitting found that the PDF rule refuses typical manuals (URL links); the cue
  list misses common phrasings, and the model then invents a document source or promises actions;
  a loose word match quotes unrelated pages; a voice note is one unreadable section; vectors arrive
  5 sections per 2 minutes (40 minutes for a manual).
- **Solution, by steps.** (1) ADR 0042 amendment: a link that only points (a URL, a page of the same
  file) no longer refuses a PDF and is never followed; every other action still refuses. (2) The cue
  grammar learns «documentación» and «mi documento». (3) The claim guard learns two closed lexicons
  and the streaming collapse knows them. (4) A word-only hit must hold at least two content words
  of the question (all of them when it has fewer). (5) Audio and video are cut into short sections, and only they are read again. (6) The
  idle backfill loops while the robot stays idle. (7) The order-dependent test is recorded as debt.
  (8) Four hardware checks and the close.
- **Left out.** The rest of the 0093 record (F-1 to F-4, F-6, F-10, F-13 to F-16, the sensitive held
  title, D-29), a «the latest note» answer, the invented figures a model may still say in a later
  sentence (the cue of Task 2 is the fix for that case), any new dependency or migration, any
  memory-engine change.

## Product decisions (approved by Pipec, 2026-12-15)

| # | Decision | Approved |
|---|---|---|
| P-1 | What in a PDF stops refusing it | **A link annotation whose action is `/URI` or `/GoTo` (same file), or that has a plain `/Dest`; an `/OpenAction` that is a destination array or a `/GoTo`.** Any other action type, anywhere, still refuses (JavaScript, Launch, remote or embedded go-to, forms, named actions, rendition, hide, reset, …), as do `/AA`, embedded or attached files, rich media, signatures and XFA. A `/Next` chain is checked to its end. A link target is never followed, opened, downloaded or stored. A refused file is processed again by dropping it again |
| P-2 | The guard's two replacements (model text only) | **«No leí ningún documento para responder eso.»** and **«Eso no lo puedo hacer.»** |
| P-3 | «según mi documentación …», «según mi documento …», «busca en mi documentación …» with no title | **The strong all-sources cue**, like «según mis documentos». «mi papel» (singular) is **not** added: it also means «my role» |
| P-4 | Which stored documents are read again after the new audio cut | **Only audio and video sources** (offered with `docs review --rereads`, under the PIN); every other source moves to the new version with no read and no model call |

## Required reading

- [ADR 0042](../../adr/0042-the-threat-model-of-a-loaded-file.md) decisions 1 and 5;
  [ADR 0040](../../adr/0040-the-relevance-gate-of-retrieval.md);
  [ADR 0043](../../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
  decisions 5, 8 and 9.
- The 0093 record's *Findings of the sitting*.
- `server/src/server/claim_guard.py` (module docstring: the lexicon rules);
  `server/src/server/memory/document_reread.py` (`_needs_the_file`, `prepare_reembeds`,
  `complete_reembeds`).

## Global Constraints

- No new dependency; no migration (schema stays 27); no change to `POST /transcribe` or the stream
  events.
- Replacement and refusal texts exactly as P-2 and ADR 0042 fix them; Spanish, tuteo neutro.
- No real household data in tests or docs: canary titles and bodies only.
- No `print`, f-strings in log calls, bare `except`, `os.path`; Google docstrings; type hints.
- Each task: the red test observed, then code, then its focused tests green, then one commit with
  `git add` of explicit paths and a Conventional Commit title of at most 72 characters.
- Never `uv sync` without `--extra cuda` (it removes the CUDA wheels). `just gate` once at Task 8,
  never while Pipec runs models on the laptop.

## Review Focus

1. A link whose `/A` is `/URI` but whose `/Next` chains to `/JavaScript` still refuses; a cyclic
   `/Next` chain ends (Task 1).
2. An `/OpenAction` that is `/URI` or JavaScript still refuses; `[page /Fit]` passes (Task 1).
3. Ordinary model sentences pass the guard unchanged: «Me contaste que renovaste tu documento.»,
   «Según tus notas, fuiste al cine.», «Todo cambio cuesta.», «Ese cambio te ayudará.», «Ese envío
   llega mañana.», «Esa carga pesa.» (Task 3).
4. A question or an offer from the model is not a claim: «¿Quieres que lo busque en tus
   documentos?», «Si quieres, lo borro.» (Task 3).
5. With the embedding model down, the backfill loop stops after one batch instead of spinning
   until its budget ends (Task 6).

## Files (the permitted scope)

| Task | Production | Tests |
|---|---|---|
| 1 | `server/src/server/memory/pdf_inspect.py`; `docs/adr/0042-the-threat-model-of-a-loaded-file.md`; `docs/adr/0043-…md` (one note line) | `tests/integration/test_document_extract.py`, `tests/integration/test_document_inbox_jobs.py` |
| 2 | `server/src/server/cognition/document_cues.py` | `tests/unit/test_document_cues.py` |
| 3 | `server/src/server/claim_guard.py`, `server/src/server/streaming_render.py` | `tests/unit/test_claim_guard.py`, `tests/unit/test_streaming_render_decisions.py` |
| 4 | `server/src/server/memory/document_search.py` | `tests/integration/test_document_search.py` |
| 5 | `server/src/server/memory/document_sections.py`, `document_store.py` (stage name), `document_reread.py` | `tests/unit/test_document_sections.py`, `tests/unit/test_document_answer.py`, `tests/integration/test_document_reread.py` |
| 6 | `server/src/server/memory/conversation_jobs.py`, `server/src/server/settings.py`, `.env.example` | `tests/integration/test_conversation_jobs.py` |
| 7 | the shared fixture found, if any | the test found |
| 8 | `docs/architecture/current-state.md`, `docs/plans/README.md`, `docs/roadmap/cognitive-roadmap.md`, `docs/evals/0094-document-adjustments-acceptance.md`, this plan | — |

## Non-goals

No extraction or storage of link targets; no system-prompt rule (the small models ignore one; the
guard is the control); no «latest document» answer; no change to the tick interval, the 180 s
open-segment rule, the memory floor, `MAX_ANSWER_CHARS` or the ADR 0040 gate function; no other
0093 finding.

---

### Task 0: Branch and baseline

- [ ] **Step 1:** `git switch -c fix/0094-document-adjustments` from an up-to-date `main`.
- [ ] **Step 2:** Run the focused baseline and save it to `.superpowers/sdd/0094/baseline.txt`:
  `uv run pytest tests/integration/test_document_extract.py tests/integration/test_document_inbox_jobs.py tests/unit/test_document_cues.py tests/unit/test_claim_guard.py tests/unit/test_streaming_render_decisions.py tests/integration/test_document_search.py tests/unit/test_document_sections.py tests/unit/test_document_answer.py tests/integration/test_document_reread.py tests/integration/test_conversation_jobs.py -q`
  Expected: all pass. A failure here is recorded before any change.

### Task 1 (F-8, F-11, P-1): Pointing links no longer refuse a PDF

**Files:** Modify `pdf_inspect.py`, ADR 0042, ADR 0043 (note). Test: `test_document_extract.py`,
`test_document_inbox_jobs.py`.

**Interfaces:** `holds_active_content(reader: PdfReader) -> bool` keeps its signature; the refusal
text `_ACTIVE` is unchanged.

- [ ] **Step 1: Write the failing tests** in `test_document_extract.py` (helpers `_text_pdf()`,
  `_saved()`):
  - `test_a_pdf_with_a_url_link_is_read` (replaces `test_a_pdf_with_a_link_is_refused`):
    `Link(rect=(50, 50, 200, 80), url="http://zz.invalid/x")` → `extract_text` returns text.
  - `test_a_pdf_with_an_internal_link_is_read`: `Link(rect=..., target_page_index=0)` → read.
  - `test_a_pdf_whose_open_action_is_a_destination_is_read`: catalog `/OpenAction` =
    `ArrayObject([page_ref, NameObject("/Fit")])` → read.
  - `test_the_link_target_is_never_in_the_text`: `"zz.invalid" not in` the extracted text.
  - `test_a_link_whose_next_action_is_javascript_is_refused` (Review Focus 1), with `/Next` as an
    indirect object → `raised.value.reason == _ACTIVE`.
  - `test_a_cyclic_next_chain_is_refused_and_ends` (Review Focus 1): action A `/URI` with `/Next`
    → B `/URI` with `/Next` → A → `_ACTIVE`, within the test's normal time.
  - `test_an_open_action_that_is_not_a_destination_or_goto_is_refused` (Review Focus 2),
    parametrized over `/URI` and `/JavaScript` → `_ACTIVE`.
  - `test_a_link_with_another_action_is_refused`, parametrized over `/Launch`, `/GoToR`, `/GoToE`,
    `/SubmitForm`, `/ImportData`, `/Named`, `/ResetForm`, `/Hide`, `/Rendition`, `/JavaScript` →
    `_ACTIVE`.
  - Rewrite `test_an_image_only_pdf_with_a_link_is_refused_before_it_is_scanned` with a `/Launch`
    link action, keeping its point (refused before the scan).
- [ ] **Step 2:** In `test_document_inbox_jobs.py`, `test_bytes_refused_for_active_content_can_be_dropped_again`:
  record a job, `finish(job_id, JobState.REFUSED, reason=<the worker's active-content reason>)`, then
  `_record(owner)` with the same `_SHA` returns a new `job_id` and `refusal is None`. It is expected
  to pass at once (the partial unique index frees a finished job's hash): it pins F-11.
- [ ] **Step 3: Run** `uv run pytest tests/integration/test_document_extract.py -q`. Expected: the
  three «is read» tests FAIL with `DocumentRefusedError`; the refusal tests pass.
- [ ] **Step 4: Implement** in `pdf_inspect.py`:
  - remove `/Link` from `_ANNOTATIONS`; `_ALLOWED_LINK_ACTIONS: Final = frozenset({"/URI", "/GoTo"})`;
  - `_refused_action(action: object) -> bool`: resolves `.get_object()` on the action, on `/Next`
    and on each element of a `/Next` `ArrayObject`; keeps a set of visited `id()`s (a revisit is a
    refusal); `True` when any `/S` is outside the allowed set;
  - `_active_annotation` refuses on `_refused_action(annotation["/A"])` when `/A` is present (a
    plain `/Dest` passes);
  - the catalog: `/AA` and `/Perms` still refuse; `/OpenAction` (resolved) passes only when it is an
    `ArrayObject` (a destination) or an action whose `/S` is `/GoTo` and whose `/Next` chain passes
    `_refused_action`;
  - the module docstring: links that only point are allowed and never followed.
- [ ] **Step 5: Run** `test_document_extract.py` and `tests/integration/test_document_range.py`.
  Expected: PASS.
- [ ] **Step 6: ADR.** ADR 0042: an *Amended by Plan 0094 (2026-12-15)* line in its header and a
  decision 6 «A link that only points», with P-1 verbatim; decision 5's F-8 sentence points to it.
  ADR 0043: one note line where it mentions F-8.
- [ ] **Step 7: Commit** `fix(documents): a pdf link that only points no longer refuses it (0094)`.

### Task 2 (F-12, F-18, P-3): The cue grammar learns «documentación» and «mi documento»

**Files:** Modify `document_cues.py`. Test: `test_document_cues.py`.

**Interfaces:** `classify_document_cue(message: str) -> DocumentCue | None` unchanged.

- [ ] **Step 1: Write the failing test.** Add to the parametrize of
  `test_each_shape_gives_its_strength_names_and_query`:
  - «Según mi documentación, ¿cuántos pines GPIO tiene la placa?» → `STRONG`, `()`, `"cuantos pines gpio tiene la placa"`
  - «según mi documento quédate con la última nota» → `STRONG`, `()`, `"quedate con la ultima nota"`
  - «Busca en mi documentación el horario del gimnasio.» → `STRONG`, `()`, `"el horario del gimnasio"`

  Add to `test_the_traps_are_no_cue`: «Según mi papel en la obra, debo llegar temprano.»
- [ ] **Step 2: Run** `uv run pytest tests/unit/test_document_cues.py -q`. Expected: the three new
  shapes FAIL (`None`); the trap passes.
- [ ] **Step 3: Implement:** `_COLLECTION: Final = r"(?:mis? (?:documentos?|documentacion)|mis papeles)"`.
  The listing and outline grammars do not change.
- [ ] **Step 4: Run** `test_document_cues.py` and `tests/unit/test_document_followup.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(cues): «mi documentación» and «mi documento» are document cues (0094)`.

### Task 3 (F-12, F-18, P-2): The guard learns a document source and an action promise

**Files:** Modify `claim_guard.py`, `streaming_render.py`. Test: `test_claim_guard.py`,
`test_streaming_render_decisions.py`.

**Interfaces (produced):**
- `DOCUMENT_REPLACEMENT: Final = "No leí ningún documento para responder eso."`
- `ACTION_REPLACEMENT: Final = "Eso no lo puedo hacer."`
- `REPLACEMENTS: Final = frozenset({REPLACEMENT, DOCUMENT_REPLACEMENT, ACTION_REPLACEMENT})`
- `claims_a_document_source(sentence: str) -> bool`, `promises_an_action(sentence: str) -> bool`
- `replace_if_claim(sentence: str) -> str`: the first that applies of `REPLACEMENT`,
  `DOCUMENT_REPLACEMENT`, `ACTION_REPLACEMENT`, else the sentence.
- `neutralize_memory_claims(text: str) -> str`: the early return checks all three lexicons;
  consecutive equal replacements collapse.
- `streaming_render.synthesize_model_sentence`: collapses on `spoken in REPLACEMENTS and spoken == last`.

- [ ] **Step 1: Write the failing tests** in `test_claim_guard.py`:
  - `test_a_document_source_the_model_cannot_have_read_is_replaced`, parametrized: «Según tu
    documentación, la placa tiene 30 pines.», «Según tus documentos, vence en marzo.», «De acuerdo
    con tu manual, se limpia con vinagre.», «Tu documento dice que son tres dosis.», «En tu
    documento aparece la fecha.» → `DOCUMENT_REPLACEMENT`.
  - `test_an_action_the_robot_cannot_do_is_replaced`, parametrized: «Solo mantendré la última
    nota.», «Lo borraré ahora.», «Eliminaré ese archivo.», «Ya lo envié.», «Te lo cambio
    enseguida.» → `ACTION_REPLACEMENT`.
  - `test_what_is_not_a_document_source_or_an_action_stays` (Review Focus 3 and 4), parametrized
    over the six sentences of Review Focus 3, the two of Review Focus 4, «No lo borraré.»,
    «Entendido.» and «Mantén la calma.» → unchanged.
  - `test_a_run_of_equal_replacements_collapses`: «Según tus documentos, sí. Según tu manual, no.»
    → `DOCUMENT_REPLACEMENT` once.

  In `test_streaming_render_decisions.py`: `test_two_document_replacements_in_a_row_are_spoken_once`.
- [ ] **Step 2: Run** both files. Expected: the new tests FAIL; the old ones pass.
- [ ] **Step 3: Implement** with the module's rules (casefold keeping accents; a question, or a
  negation in the three words before, cancels; a condition `si|cuando|ni` cancels a promise):
  - document source: `\b(?:según|de\s+acuerdo\s+con|conforme\s+a)\s+(?:tu|tus)\s+(?:documentación|documentos?|papeles?|archivos?|manual(?:es)?)\b`;
    `\b(?:tu|tus)\s+(?:documentos?|papeles?|archivos?|manual)\s+(?:dice|dicen|indica|indican|aparece|aparecen|menciona)\b`;
    `\ben\s+tu\s+(?:documento|papel|archivo|manual)\s+(?:aparece|dice|sale|figura)\b` («notas» is
    left out: a recall answer may say «según tus notas»);
  - action promise, closed verbs `mantener, borrar, eliminar, olvidar, cargar, subir, enviar,
    cambiar, activar, desactivar`: a **future or past** first-person form (`mantendré`, `borraré`,
    `borré`, `eliminaré`, `eliminé`, `olvidaré`, `olvidé`, `cargaré`, `cargué`, `subiré`, `subí`,
    `enviaré`, `envié`, `cambiaré`, `cambié`, `activaré`, `activé`, `desactivaré`, `desactivé`)
    after a clitic `(?:te\s+|se\s+)?(?:lo|la|los|las)` or followed by a determiner
    `(?:el|la|los|las|ese|esa|eso|esto|tu|tus)`; a **present** form (`mantengo`, `borro`, `elimino`,
    `olvido`, `cargo`, `subo`, `envío`, `cambio`, `activo`, `desactivo`) only after that clitic;
    «solo mantendré» needs nothing. The module docstring names the new lexicons.
  - `streaming_render`: import `REPLACEMENTS` and use it in the collapse.
- [ ] **Step 4: Run** `test_claim_guard.py`, `test_streaming_render_decisions.py`,
  `tests/unit/test_text_turn.py`, `tests/unit/test_text_turn_follow_up.py`,
  `tests/unit/test_recall_answer.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(guard): the model never claims a document or an action (0094)`.

### Task 4 (F-5): A word-only hit must hold two of the question's content words

**Files:** Modify `document_search.py`. Test: `test_document_search.py`.

**Interfaces:** `search_documents(...)` unchanged; the ADR 0040 gate function is not changed.

- [ ] **Step 1: Write the failing tests** (fixtures `owner`, `_document`, `_search`; `_GATE` is
  0.30 / 0.40), each also run with the production gate `gate_near_or_named(vector=0.22, words=0.61)`:
  - `test_a_type_word_alone_does_not_quote_an_unrelated_section`: «Hoja clínica canaria» with
    «Nota de evolución: paciente estable, control en dos semanas» at distance 0.38; ask «Según mis
    documentos, ¿cuál es la última nota de voz?» → `found.hits == []`.
  - `test_one_shared_word_does_not_quote_an_unrelated_story`: «Cuento canario» with «En el
    cumpleaños hubo pastel de chocolate» at 0.38; ask «Según mis documentos, ¿quién fue el invitado
    del cumpleaños?» → `found.hits == []`.
  - `test_a_section_holding_every_content_word_still_passes`: «El invitado del cumpleaños fue el
    tío canario» at 0.38, the same question → one hit.
  - `test_a_word_hit_holding_two_content_words_still_passes` (no recall loss): «Manual de la placa
    canaria» with «Los pines GPIO se conectan al sensor» at 0.38; ask «Según mis documentos, ¿cuántos
    pines GPIO tiene la placa?» → one hit, though «tiene» is not in the body.
  - `test_without_vectors_a_question_with_no_specific_words_finds_nothing`: the three bodies with
    distance `None`, `up=False` → `[]` each (ADR 0040: no distance admits only a named thing).
- [ ] **Step 2: Run** them. Expected: the first two FAIL (one hit each); the others pass.
  If the first two pass, the cause is elsewhere: stop and report which path the live question took
  before changing code.
- [ ] **Step 3: Implement** in `document_search`: `_held_count(section: DocumentSection, words: frozenset[str]) -> int`
  (how many of *words* the section holds, by the same per-word rule as `_holds`); in `_gated`,
  `by_words = s.id in words and _held_count(s, query_words) >= min(2, len(query_words))`, where
  `query_words = frozenset(content_words(cue.query))` (for the F-5 questions: «invitado,
  cumpleanos» and «ultima, nota, voz»). The terms sent to the index do not change.
- [ ] **Step 4: Run** the whole `test_document_search.py`, `tests/unit/test_document_access.py` and
  `tests/integration/test_document_access*.py` if present. Expected: PASS, named-title and dose
  tests included. A named-title or dose test that breaks is a stop: report it.
- [ ] **Step 5: Commit** `fix(search): one shared word no longer quotes a document (0094)`.

### Task 5 (F-17, P-4): A voice note is cut into sections that can be read aloud

**Files:** Modify `document_sections.py`, `document_store.py`, `document_reread.py`. Test:
`test_document_sections.py`, `test_document_answer.py`, `test_document_reread.py`.

**Interfaces (produced):** `AUDIO_SECTION_MAX_CHARS: Final = 160` in `document_sections` (equal to
`document_answer._LEAD_IN_MAX_CHARS`, pinned by a test, not imported: `document_answer` imports
`document_sections`); `_needs_the_file(stored: Stages | None, current: Stages, fmt: str) -> bool`;
`_CHUNKER_FORMATS: Final = {"sections-v3": frozenset({"audio", "video"})}`.

- [ ] **Step 1: Write the failing tests:**
  - `test_document_sections.py::test_an_audio_transcript_is_cut_into_short_sections`: an
    `ExtractedText` of format `audio`, two pages of about 600 characters of punctuated canary
    sentences → every body `<= AUDIO_SECTION_MAX_CHARS`, and `" ".join(bodies)` equals the pages'
    text with whitespace collapsed and joined by `" "`.
  - the same for `video`.
  - `test_an_audio_sentence_longer_than_the_cap_is_never_cut`: one 300-character sentence → one
    section of 300 characters (a sentence stays whole up to `SECTION_MAX_CHARS`, so an exception
    never leaves what it excepts).
  - `test_a_pdf_keeps_the_section_cap`: a PDF page of 1,000 characters is one section.
  - `test_the_audio_cap_is_the_answer_lead_in_cap`: `AUDIO_SECTION_MAX_CHARS == document_answer._LEAD_IN_MAX_CHARS`.
  - `test_document_answer.py::test_a_voice_note_with_negations_is_read_not_pointed_to`: a
    one-paragraph canary transcript of about 900 characters with three sentences holding «no», cut
    by `cut_sections` and asked about a word of its fourth sentence → the answer is not
    `DOCUMENT_TOO_LONG_EXCEPTION` and quotes that sentence.
  - `test_document_reread.py::test_a_chunker_change_rereads_only_audio_and_video`: a source stored as
    `pdf` with `chunker=sections-v2` is classified `reembed` and `complete_reembeds` moves it to the
    current version with no embedding call; an `audio` source with `sections-v2` is classified
    `reread`.
- [ ] **Step 2: Run** them. Expected: FAIL.
- [ ] **Step 3: Implement:** in `cut_sections`, for `text.format in {"audio", "video"}`, pack whole
  sentences up to `AUDIO_SECTION_MAX_CHARS`, a longer sentence alone up to `max_chars`; in
  `document_store._PIPELINE_STAGES`, `chunker=sections-v3`; in `document_reread`, `_needs_the_file`
  takes the source's format and counts a chunker change only for the formats `_CHUNKER_FORMATS`
  names for the current chunker (an extractor change still counts for every format); its callers
  pass the stored format.
- [ ] **Step 4: Run** `test_document_sections.py`, `test_document_answer.py`,
  `test_document_reread.py`, `tests/integration/test_document_queue.py`. Expected: PASS.
- [ ] **Step 5: Commit** `fix(documents): a voice note is cut into sections it can read (0094)`.

### Task 6 (F-7, F-9): The backfill loops while the robot stays idle

**Files:** Modify `conversation_jobs.py`, `settings.py`, `.env.example`. Test:
`test_conversation_jobs.py`.

**Interfaces (produced):** `settings.document_backfill_budget_s: float = 300.0`
(`DOCUMENT_BACKFILL_BUDGET_S`, `gt=0`); `_sections(client) -> _Done | None` keeps its signature.

- [ ] **Step 1: Write the tests** (fixtures `database`, `gate`, `clock`; patch
  `conversation_jobs.backfill_sections` with an `AsyncMock`; the `pieces` fixture is not used):
  - `test_the_document_backfill_runs_batches_until_nothing_is_stored`: side effect `[5, 5, 3, 0]` →
    awaited 4 times in one tick. Expected now: FAIL (awaited once).
  - `test_the_document_backfill_stops_at_its_budget`: the patched `utc_now` advances past
    `document_backfill_budget_s` after batch 2 → awaited twice. Expected now: FAIL.
  - `test_the_document_backfill_stops_when_a_turn_arrives`: the gate turns busy after batch 1 →
    awaited once, `complete_reembeds` awaited, no `outcome=failed` log. Regression pin (passes now).
  - `test_the_document_backfill_stops_when_the_model_is_down` (Review Focus 5): side effect `[0]`
    with sections still pending → awaited once. Regression pin (passes now).
- [ ] **Step 2: Run** them. Expected: the first two FAIL, the last two pass.
- [ ] **Step 3: Implement** `_sections`: `prepare_reembeds()`; loop `backfill_sections(client)`
  while the last batch stored more than 0, `utc_now()` is before the start plus
  `document_backfill_budget_s`, and `_require_idle("document_sections")` passes before every batch
  after the first; catch `_TickInterrupted` inside `_sections`, then always `complete_reembeds()` and
  return `_Done(None, "embedded")` when anything was stored. A batch of only refused sections stores
  0 and ends the loop; the next tick goes on (accepted). A turn waits at most one batch (5 embedding
  calls). The setting gets its comment in `settings.py` and its line in `.env.example`.
- [ ] **Step 4: Run** the whole `test_conversation_jobs.py`. Expected: PASS.
- [ ] **Step 5: Commit** `perf(documents): vectors are backfilled while the robot is idle (0094)`.

### Task 7: The order-dependent test (debt)

- [ ] **Step 1:** Ask Pipec which test it is; if he does not know, run the two candidates that failed
  in 0093 runs
  (`tests/integration/test_document_queue.py::test_a_recording_is_read_in_batches_of_minutes_through_the_injected_transcriber`,
  `tests/integration/test_document_range.py::test_a_child_that_floods_stderr_without_progress_still_meets_its_deadline`)
  alone, then their whole file, then the CI selection under `-n auto`, three times each, and save
  the outcomes to `.superpowers/sdd/0094/order-test.txt`.
- [ ] **Step 2:** Record it in `current-state.md` § *Active hardening status* as testing debt, with
  its reproduction command (or «not reproduced in N runs»).
- [ ] **Step 3:** Fix it only if the cause is a shared fixture or global that Tasks 1-6 touch; then
  commit `test: <what> no longer depends on the order (0094)`. Otherwise no code change.

### Tasks added during the execution (approved by Pipec)

- **Task 9 (2026-12-22): an exception in its own sentence.** «Dale dos cucharadas. Salvo si tiene
  fiebre.» is quoted whole, in documents, recordings and the paper answer.
- **Task 10 (2026-12-23): a web address is said as «un enlace».** `memory/spoken_links.py`. In doubt
  the text is said: a lost word of a health text is worse than a heard address.
- **Task 11 (2026-12-23): «¿qué es X?» gets the definition.** `cognition/definition_cues.py`; a
  sentence that defines the term goes first, with no model.

Task 7 ended in a change after all: the tests that hold a real child process carry the marker
`process` and `just test` runs them in a second, serial pass. The audit ignores one Pillow advisory
with no fixed version (CVE-2026-137940), whose module the project never uses.

### Task 8: Gate, hardware, close

- [ ] **Step 1:** `just gate`. Expected: green; saved to `.superpowers/sdd/0094/gate-final.log`.
- [ ] **Step 2: Hardware, one step per message with Pipec's «listo»:**
  1. The original 87-page manual, with its links, dropped again in `inbox/normal/`: read,
     `docs review`, stored.
  2. «Según mi documentación, ¿…?» about it: the document route answers; a free question the
     model answers carries no «según tu documentación».
  3. A stored voice note offered by `docs review --rereads`, approved, then asked about: a passage
     is read, not «Es largo y tiene una excepción»; no PDF was offered for a re-read.
  4. From the manual's store, the minutes until every section has a vector.
- [ ] **Step 3:** Write `docs/evals/0094-document-adjustments-acceptance.md` (outcomes only, no
  titles); update `current-state.md`, the board (NOW → 9c, next free numbers), the roadmap and this
  plan's status in the same PR; regenerate the Archify diagram if `current-state.md` changed its
  architecture text.
- [ ] **Step 4:** Commit, push, PR, squash after CI; remind Pipec to copy `docs/` to Drive.

## Exit criteria

1. A PDF whose only actions are URL and internal links is read; every other action, a cyclic chain
   and a non-destination open action refuse; a refused file dropped again gets a new job.
2. «según mi documentación / mi documento» and «busca en mi documentación» give the strong
   all-sources cue; «según mi papel en …» stays no cue.
3. The F-12 and F-18 sentences are replaced; the existing guard tests and the Review Focus 3-4
   sentences are unchanged; a run of equal replacements is spoken once.
4. *Amended (Pipec, 2026-12-22):* in a question over every document a hit found by its words holds two
   content words, or one when its distance is under 0.36. The voice-note phrase of F-5 quotes nothing
   unrelated; the birthday phrase still can (accepted). Named-title and dose tests pass.
5. Audio and video sections are at most 160 characters (a longer sentence stays whole, and one with a
   prohibition or an exception keeps what it governs, up to 1,200); a voice note
   with negations is read, in a test and on hardware; only audio and video sources are re-read.
6. One idle tick embeds until nothing is stored or `DOCUMENT_BACKFILL_BUDGET_S` is spent; a turn
   waits at most one batch; on hardware the manual's 105 sections have vectors within 5 minutes of
   idle.
7. `just gate` green; record, board, roadmap and current-state updated in the same PR.
