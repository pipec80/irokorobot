# 0096 — Documents and memories inside the conversation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (one implementer, one
> review at the end). Steps use checkbox (`- [ ]`) syntax for tracking.

> **Status:** **Implemented** 2026-12-24 (approved by Pipec that day, with its merge once everything is
> green); its hardware checks (Task 8 Step 4) ran in part that day ([record](../../evals/0096-inside-the-conversation-acceptance.md)):
> the question with no cue failed and Pipec keeps the cue, with the switch off; the exam and the
> relative are left. Executed on
> `feat/0096-inside-the-conversation`, one PR.

**Goal:** A question answered by the owner's own documents is answered from them with no command, and
a question about a relative is answered with what the owner told about that person.

**Architecture:** One new last step in `CognitiveController.decide`, after every closed branch, asks
the existing document answerer with an *uncued* cue. New ways of asking are closed forms in
`cognition/document_cues.py`. A result line and the newest document of a kind are read in the memory
layer with no model. The relative's answer reuses recall and the pending topics.

**Tech Stack:** Python 3.12, FastAPI, SQLite with FTS5 and `sqlite-vec`, granite-embedding:278m and the
3B model on Ollama. No new dependency, no migration, no wire or robot change.

**Spec:** [ADR 0044](../../adr/0044-documents-inside-the-conversation.md); required reading: ADR 0034
decision 3, ADR 0040, ADR 0043 decision 5, ADR 0028 decisions 5 and 9.

## Global Constraints

- With `DOCUMENT_UNCUED_ENABLED` off, every turn but the new closed forms is today's, byte for byte.
- No document text, title, question or name in a log: ids, closed words, counts and distances only.
- Every quoted number is a substring of the section. The robot never says good, bad, high or low.
- With no cue only `normal` documents are read; the policy and the audit row come before the read.
- An uncued or context answer never enters continuity and is recorded as today's markers.
- Invented canaries only. Spanish spoken phrases in tuteo, constants in `cognition/response_plan.py`.

## Review Focus

1. An ordinary question with a word of a document («¿qué es un volcán?») keeps its conversation answer
   unless the limit passes. → Tasks 1 and 2.
2. A stranger or a second face hears nothing that tells a document exists. → Tasks 2 and 3.
3. A search that fails or is slow leaves the turn as ordinary conversation. → Task 2.
4. A result line with the previous result beside the new one («Glucosa 92 88 70-99») is quoted as
   written, never read as one value. → Task 6.
5. Two relatives with the same name, or a name inside another word, never bring another person's
   memory. → Task 7.

## Files (the permitted scope)

| Task | Production | Tests |
|---|---|---|
| 1 | `scripts/uncued_bench.py` (new), `docs/evals/0096-uncued-bench.md` (new) | `tests/unit/test_uncued_bench.py`, `tests/fixtures/documents/uncued.json` (new) |
| 2 | `cognition/document_cues.py`, `cognition/controller.py`, `memory/document_access.py`, `memory/document_search.py`, `memory/document_answer.py`, `routers/transcribe.py`, `settings.py`, `.env.example` | `tests/unit/test_uncued_documents.py` (new), `tests/unit/test_controller_documents.py`, `tests/integration/test_document_routes.py` |
| 3 | `cognition/response_plan.py`, `routers/transcribe.py`, `cognition/controller.py` | the three of Task 2 |
| 4 | `cognition/document_cues.py`, `cognition/document_types.py` | `tests/unit/test_document_cues.py` |
| 5 | `cognition/document_cues.py`, `cognition/response_plan.py`, `memory/document_search.py`, `memory/document_access.py`, `memory/document_answer.py` | `tests/unit/test_document_cues.py`, `tests/integration/test_newest_document.py` (new) |
| 6 | `memory/exam_line.py` (new), `memory/document_answer.py`, `cognition/response_plan.py` | `tests/unit/test_exam_line.py` (new), `tests/unit/test_document_answer.py` |
| 7 | `memory/person_context.py` (new), `cognition/controller.py`, `cognition/response_plan.py`, `routers/transcribe.py` | `tests/integration/test_person_context.py` (new), `tests/unit/test_controller_recall.py` |
| 8 | `docs/` of the closing | — |

Production paths are under `server/src/server/`. A test file whose name differs in the repository is
used under its real name, and the ledger says so.

## Non-goals

Learning from documents. Several people in one answer. The follow-up of an uncued answer beyond
today's slot. Any interpretation of a value. A new model, a new table, the chat route.

## Baseline

- [ ] Branch from `main`; run the document, controller and recall tests and record the count.

### Task 1: The limit, measured on questions it did not see

**Files:** as in the table. **Produces:** the value of `DOCUMENT_UNCUED_MAX_DISTANCE`, and whether
the switch may be recommended on.

- [x] **Step 1:** Write `uncued.json`: at least 12 invented documents (prescription, exam, discharge
  note, manual, letter, contract, story, school text) and two disjoint sets, `calibration` and
  `acceptance`, each with 30 questions a document answers (with the document's key) and 60 ordinary
  ones, a third of them sharing a word with a document.
- [x] **Step 2: Write the failing tests** of the pure part:
  `test_the_two_sets_share_no_question`,
  `test_choose_limit_takes_the_largest_with_no_more_intruders_than_allowed` —
  `choose_limit([(0.20, True), (0.30, False), (0.33, True), (0.36, False)], max_intruders=1)` is
  `0.33`; `test_there_is_no_limit_when_the_nearest_is_an_intruder` —
  `choose_limit([(0.20, False), (0.30, True)], max_intruders=0)` is `None`.
- [x] **Step 3:** Run them. Expected: FAIL, the module does not exist.
- [x] **Step 4:** Implement `choose_limit(rows: Sequence[tuple[float, bool]], *, max_intruders: int)
  -> float | None` (a row is the nearest distance and whether the document was the right one; a
  question is accepted when its distance is **at or under** the limit) and the bench: the real
  pipeline (`search_documents`) on a temporary database, over `uncued.json`, printing right, wrong
  document and intruders per set, and the added milliseconds per question.
- [x] **Step 5:** Run the tests (PASS), then the bench: choose on `calibration` with `max_intruders=1`,
  apply **once** to `acceptance`. Accepted when `acceptance` has at most 1 intruder in 60 and no
  wrong document. Otherwise the switch stays off, the record says so, and the other tasks go on.
- [x] **Step 6:** Commit `test(documents): the limit of an uncued question, measured (0096)`.

### Task 2: The uncued step

**Interfaces — Produces:** `DocumentCue.uncued: bool = False`;
`uncued_cue(message: str) -> DocumentCue | None` in `document_cues.py`;
`word_quotation(question: str, search: DocumentSearch) -> str | None` in `document_answer.py`.

- [x] **Step 1: Write the failing tests.** Cue: «¿para qué sirve el losartán?» gives a weak cue with
  `uncued`, no `named`, and «losartan» in `query`; «cuéntame un chiste» (no question) and «¿cómo
  estás?» (no content word) give `None`. Controller, with a fake answerer: called once, last, only
  for ordinary conversation; not called with the switch off, for a statement, for a stranger, or when
  recall, the household or a cued document took the turn; `text=None` leaves `None` (ordinary
  conversation) and never «No lo encuentro en tus documentos.». Access: `levels` is `{"normal"}`
  even with one face; the audit row exists before the search; a raising search gives `text=None`.
  Search: hits whose nearest distance is over `document_uncued_max_distance`, or unknown, are none.
  Wording: a section with no sentence to quote gives `None`.
- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement. Settings `document_uncued_enabled: bool = False` and
  `document_uncued_max_distance: float` (Task 1's value, `gt=0`, `lt=2`), in `.env.example`. In
  `decide`, when the decision is `None` and the need is `GENERIC_CONVERSATION`, build the cue and
  call `_document_answerer`, cached per event. In `document_reply` an uncued cue uses the normal level,
  and its failure and empty outcomes give `text=None`; its log route is `uncued`. `word_quotation`
  shares `_compose`'s steps and returns `None` where `word_document` says `DOCUMENT_NO_SENTENCE` or
  `NOT_IN_DOCUMENTS`; a long section's pointer is kept.
- [x] **Step 4:** Run them, then every document, controller and contract test. Expected: PASS.
- [x] **Step 5:** Commit `feat(documents): a question may be answered from a document (0096)`.

### Task 3: A sensitive title said with no cue

**Interfaces — Consumes:** Task 2's step. **Produces:** `DOCUMENT_RESERVED: Final = "Eso está en un
documento reservado. Pregúntamelo diciendo «según mis documentos»."`

- [x] **Step 1: Write the failing tests** on the stream route with a sensitive title held: the owner
  alone hears `DOCUMENT_RESERVED` and the title is in no log; the owner with a second face, and a
  stranger, get ordinary conversation; with the switch off the turn is today's.
- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement in the uncued step, after the speaker is identified and before the search:
  `held_title_cue` against the `sensitive` titles, read only when `readable_levels` allows them.
- [x] **Step 4:** Run them. Expected: PASS.
- [x] **Step 5:** Commit `feat(documents): a reserved document is said, never named (0096)`.

### Task 4: More ways of asking

- [x] **Step 1: Write the failing tests**, one per form, and a near miss for each:

  | Said | Cue | Near miss, no cue |
  |---|---|---|
  | «¿qué dicen mis documentos sobre la garantía?» | strong, all, «la garantia» | «¿qué dicen los expertos sobre la garantía?» |
  | «¿tengo algún documento sobre la garantía?» (also «papel», «de») | strong, all | «¿tengo algún problema?» |
  | «¿tengo algo sobre la garantía?» | weak, all | «¿tengo algo mañana?» |
  | «¿qué me recetaron para la presión?» (also «me recetó el médico») | weak, all, «recetaron presion» | «¿qué me recomiendas para la presión?» |
  | «¿qué dice mi examen de sangre sobre la glucosa?» | strong, named «examen sangre» | «¿qué dice el examinador sobre mí?» |

- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement as closed patterns beside `_ALL_SOURCES`; add «examen» to `DOCUMENT_TYPES`.
- [x] **Step 4:** Run them, then the document bench. Expected: PASS and no document lost.
- [x] **Step 5:** Commit `feat(documents): more ways of asking for a document (0096)`.

### Task 5: The newest one of a kind

**Interfaces — Produces:** `DocumentCue.newest: bool = False` (with `named` holding the type and any
other word said); `DOCUMENT_NEWEST = "El más reciente es {title}{date}."`,
`DOCUMENT_NEWEST_UNDATED = "Tengo documentos de ese tipo, pero ninguno dice su fecha."`

- [x] **Step 1: Write the failing tests.** «¿cuál fue mi último examen?», «¿cuándo fue mi último examen
  de sangre?» answer the title and date of the newest by `document_date`; an undated one never wins;
  all undated: `DOCUMENT_NEWEST_UNDATED`; none held: today's «No lo encuentro en tus documentos.»;
  «¿qué dice mi último examen sobre la glucosa?» quotes only the newest; a sensitive one needs one
  face. Near misses with no cue: «¿cuál fue mi último trabajo?», «¿qué es lo último que te dije?».
- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement: the title step keeps titles that hold the named words, the type included
  this time; `newest` then keeps the greatest `document_date`. `word_newest` says the title through the
  same guards as `word_listing`.
- [x] **Step 4:** Run them. Expected: PASS.
- [x] **Step 5:** Commit `feat(documents): the newest document of a kind (0096)`.

### Task 6: A result next to its own range

**Interfaces — Produces:** `read_result(line: str) -> str | None` in `memory/exam_line.py`.

- [x] **Step 1: Write the failing tests:**

  | Line | Said |
  |---|---|
  | `Glucosa 92 mg/dL 70 - 99` | `Glucosa: 92 mg/dL; el examen indica de 70 a 99` |
  | `Hemoglobina: 13,5 g/dL (12,0 - 16,0)` | `Hemoglobina: 13,5 g/dL; el examen indica de 12,0 a 16,0` |
  | `Colesterol total 210 mg/dL * hasta 200` | `Colesterol total: 210 mg/dL; el examen indica hasta 200` |
  | `Triglicéridos 150 mg/dL H < 150` | `Triglicéridos: 150 mg/dL; el examen indica menos de 150` |
  | `Creatinina 0,87 mg/dL` | `Creatinina: 0,87 mg/dL` |
  | `Glucosa 92 88 70-99`, `Tomar 2 cada 8 horas`, `Calle Canaria 123`, `Total $12.345` | `None` |

  A property test: every number said is a substring of the line, and no said text holds «alto»,
  «bajo», «normal», «H» or «*». In the answer: a glucose question over such a line says it after
  «Según {título}, página N:», and a line with `None` is quoted as today.
- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement: a closed row (a name of letters, one value, a unit of a closed list of
  laboratory units, an optional mark, an optional range `a - b`, «hasta b», `< b`, `> a`). A value
  with no known unit is no result. The guards of the answer judge the line as written.
- [x] **Step 4:** Run them, then every document answer test. Expected: PASS.
- [x] **Step 5:** Commit `feat(documents): a result is read with its printed range (0096)`.

### Task 7: A relative answered with context

**Interfaces — Produces:** `person_context(actor, name, relation, *, question, correlation_id, now,
client) -> str | None` in `memory/person_context.py`; `PERSON_PENDING = "Tienes pendiente: {topic}."`

- [x] **Step 1: Write the failing tests** with invented names: the fixed sentence comes first and
  unchanged; one memory that names the person follows; a memory of another person, or of the name inside
  another word, never does; with no memory by name, one that says «mi hija» counts only when a single
  daughter is registered; a normal pending topic naming the person is added, a `medical` one never;
  nothing found, two names in the answer, recall off, a stranger, a failing search or a failing model
  give today's answer or the template, never an error.
- [x] **Step 2:** Run them. Expected: FAIL.
- [x] **Step 3:** Implement with `recall_reply` (its policy, audit and wording), a strong `RecallCue`
  whose `query` and `specific` hold the name, and `topic_texts` filtered by whole words. Called from
  `_relatives_plan` and `_sided_relatives_plan` for exactly one name.
- [x] **Step 4:** Run them, then the recall and controller tests. Expected: PASS.
- [x] **Step 5:** Commit `feat(memory): a relative is answered with what you told me (0096)`.

### Task 8: Gate and close

- [x] **Step 1:** One review of the whole branch; fix what is Critical or Important.
- [x] **Step 2:** `just gate`, alone. Expected: green.
- [x] **Step 3:** ADR 0044 and its index, notes in ADR 0034 and 0028, `current-state.md`, the board, the
  roadmap row, this plan's status. Push, PR, squash on green CI.
- [ ] **Step 4:** Its hardware checks join the last sitting: a question with no cue answered from a
  document; five ordinary questions that stay conversation; the last exam and one of its values with
  its range; one relative with context; the added wait, said by the owner.

## Deviations made in execution

- Task 4: «¿qué me recetaron para…?» searches with the whole question, which finds the prescription where
  the short query did not; a weak cue that names no document yields to the household and secret rules.
- Task 6: `H` before a range («H < 150», «H 13 - 17») may be the men's range, so that line is quoted as
  written; so is a range that reads as a date. The table above keeps the plan's first row.
- Task 7: `person_context` takes the relative's word, not the question, and reads the pending topics
  through a new `upcoming_topics`; the name counts only with its capital and with no other name joined.
- Final review: only the document of the nearest section answers a question with no cue, and «examen» is a
  type for the closed cues only.

## Rollback boundary

`DOCUMENT_UNCUED_ENABLED=false` undoes Tasks 2 and 3. Every task is one commit, with no migration, so
each is reverted alone.

## Exit criteria

The bench's result is recorded, whatever it says; the gate and the CI are green; the hardware checks
are listed in the last sitting.
