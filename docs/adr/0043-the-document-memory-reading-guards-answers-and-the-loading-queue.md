# 0043 — The document memory: complete reading, precise guards, faithful answers and a loading queue

- **Status:** **Accepted** for decisions 1 to 7 (2026-12-08, [Plan 0092](../plans/completed/0092-document-reading-quality.md)
  closed on real hardware, [record](../evals/0092-document-quality-acceptance.md), with the
  deviations below); **Accepted** for decisions 8 and 9 (2026-12-15, [Plan 0093](../plans/completed/0093-the-document-loading-queue.md)
  closed on real hardware, [record](../evals/0093-document-queue-acceptance.md), with the
  deviations of *Deviations at implementation (Plan 0093)*). Pipec accepted
  every recommended option of its design draft on 2026-11-30 (D-1 to D-19) and chose the deadline
  per page for decision 4 (D-20).
- **Date:** 2026-11-30
- **Builds on:** [ADR 0031](0031-the-memory-engine-boundary.md) (the engine, CoALA, decision 13:
  documents as a source), [ADR 0034](0034-documents-and-reading-through-the-camera.md),
  [ADR 0038](0038-the-memory-engines-storage-foundation.md) (idempotent jobs, the deletion
  protocol, the comparison contract), [ADR 0040](0040-the-relevance-gate-of-retrieval.md),
  [ADR 0041](0041-reading-and-explaining-a-paper.md), [ADR 0042](0042-the-threat-model-of-a-loaded-file.md),
  and the target of [`rag-and-memory-retrieval.md`](../architecture/rag-and-memory-retrieval.md)
  (§8 to §10, §15 to §18, §22 to §24).
- **Amends:** ADR 0034 decision 1 (a second door: the inbox of a running server) and deviations 1
  (a document date and a replace) and 12 (a flagged section is dropped, not the document); ADR 0042
  decisions 3 (the code rule of a PDF), 4 (the time rule of a long reading) and 5 (the original
  file is kept); Plan 0088 D-3 (the benches' holdout).
- **Delivers:** the professional floor of the document RAG on the laptop, and the slots through
  which better engines enter later. Row **9d** of the
  [path to the finish line](../roadmap/cognitive-roadmap.md#closing-path-of-conversational-memory)
  (to be added when Plan 0091 merges).

## Context

1. **The household's real files are long and mixed.** Manuals and medical files of 100 to 200
   pages and more mix typed pages, scanned pages, photographs saved as PDF and printed forms filled
   in by hand. Plans 0088, 0090 and 0091 built the safe core (the threat model, the hybrid search
   with its gate, the extractive answer with no model, levels, the deletion register).
2. **What a review found on `main` (`fdbd66c`), each reproduced with invented text:**
   - *Reading.* A PDF is decided per document (`document_extract._pdf_pages`): in a mixed PDF the
     scanned pages come out empty, silently. No section stores its page (`migration_023`); the OCR's
     confidence is dropped; repeated headers are indexed; nothing records which extractor, chunker
     or model produced a section.
   - *Guards.* The secret detector refuses legitimate text: «Es clave mantener la dosis de 500mg»,
     «El Código Civil, artículo 1545», «código de error 4021», «pin GPIO17», «MODELO WM12
     INSTRUCCIONES DE USO» (read as an IBAN); one hit refuses a whole file. The order filter drops
     «Si el paciente ignora los síntomas…».
   - *Answers.* Word overlap picks sentences without their context: «PROHIBIDO / Usar lejía en la
     ropa de color.» is answered «Usar lejía en la ropa de color.»; the 220-character cut drops
     «…excepto si tiene insuficiencia renal…, no debe superar uno»; with no shared word an unrelated
     first sentence is quoted; two sections are joined unmarked; no page can be named.
   - *Measurement.* The `check` half takes part in choosing the thresholds (`_meets_hard` requires
     it), so it is not a holdout; the document bench no longer reproduces the configured pair
     (0.22 / 0.61); the bench has three short documents; the camera OCR is tested on one clean card.
3. **Plan 0091's hardware acceptance (2026-11-30, row 5b):** a real 750-page scanned PDF was cut
   by the child's total time limit (about 4 s per page at the start, dense pages above the 5 s
   average of ADR 0042 decision 4); a 4-page scan loaded. Nothing was stored. The same acceptance
   left two reading findings: tables have only two minimal rules (no strategy for forms, merged
   cells or several tables in a sheet), and a voice note named by its type and title inside «según
   mis documentos» was not found.
4. **The question arrives through Whisper**, so a medicine's name may be misheard; numbers and
   units are written differently in questions and documents; manuals are often bilingual; units
   and abbreviations are read wrongly aloud («$» as «dólar», Plan 0090).
5. **Loading is one door, with the server stopped,** and the reading is all or nothing: the child
   returns every page at the end, so a kill at page 700 loses 700 pages; a long scan blocks the
   robot for an hour; the child loads its own Whisper.

## Decision

### 1. A PDF is read page by page

Each page is read from its text layer if it has one, else rendered by PDFium and read by the OCR.
Every PDF may hold 1,000 pages (the scan's cap); the section cap stays 4,000 for a PDF and 2,000
for every other format. **A code in a PDF is never decoded nor followed, and no longer refuses it**
(the photograph's rule, for every page): this replaces ADR 0042 decision 3's refusal of a
text-layer PDF with a code and ADR 0034 deviation 13's code clause. Active content still refuses a
PDF whole.

### 2. Every section is traceable

A section stores `page_from` and `page_to` (NULL for Markdown, text and the camera), the lowest OCR
line confidence of its text (NULL when no OCR read it), and its language (`es`, `en`, `pt`, by a
deterministic stop-word ratio). A source stores its `pipeline_version` (extractor, chunker,
contextualizer and embedding model). One migration, `ADD COLUMN` only. Lines repeated on more than
half of the pages are dropped from the canonical text and a word hyphenated across lines is
joined; codes, units and accents are kept. The embedding of a section is computed over
«{título} · {ruta de encabezados} · página N» followed by its body, counted inside the model's
512-token window. **Office tables keep their own structure:** a Word form reads each label with its
value and a vertically merged cell once, attached to the rows it spans; an Excel sheet with several
tables separated by blank rows gives each its own header row; Plan 0091's two rules (a one-cell row
above a table is its title; a Word table with no header row is read «celda; celda») stay as the
fallback.

### 3. The guards are precise

- **The secret detector** keeps ADR 0029 decision 5 (a code never enters a document) with closed
  shapes that do not catch ordinary Spanish: «clave» is a secret word only as a noun in a secret
  shape («la/mi/tu/su clave», «clave de(l) wifi/acceso/…», «clave:», «clave es»); «código» with
  digits is not a code after a qualifier (civil, sanitario, del trabajo, postal, de error, de
  producto, de barras) or «artículo»; an IBAN needs an ISO country and its mod-97 check; «pin»
  needs an all-digit value; «token» a separator.
- **A flagged section is dropped, not the document** (amends ADR 0034 deviation 12's consequence):
  the owner is told how many sections were dropped and why; the code still never enters.
- **The order filter** reads «ignora / olvida» as an order only in the imperative at the start of a
  sentence or next to instrucciones, reglas, lo anterior or tus.
- **A media file is what it says, and FFmpeg follows nothing** (completes ADR 0042 decision 1; found
  by an automated security review on 2026-11-30): the gate checks the magic bytes of every audio
  and video format, and the child opens a container only with its extension's demuxer, the `file`
  protocol alone and a closed list of demuxer names, so a playlist disguised as audio never makes a
  request or opens another file.

### 4. A long reading has a deadline per unit (*Pipec, 2026-11-30, D-20*)

For a scanned PDF and for media the child must report each page or minute within
`DOCUMENT_UNIT_STALL_S` (30 s); silence past it kills the child. The total limit of
ADR 0042 decision 4 is replaced for these formats by that deadline and the existing page and minute
caps (which bound the whole). Text, Office and text-layer files keep their 30 s. *Added by Plan 0093
(Pipec, 2026-12-15):* until a per-unit child has reported its first unit read, its window is the
30 s plus `DOCUMENT_CHILD_START_S` (60 s), so the interpreter's start, the file's opening and the
OCR's load are not counted as a stall; once that first unit is reported the window is the plain
30 s per unit, and a child never gets the allowance twice. The child also runs
under a memory cap (a Windows Job Object, `RLIMIT_AS` on Linux) at its measured peak plus a margin,
and inside the server its reading never blocks the event loop.

### 5. The answer stays faithful, with no model

The answer remains extractive (Plan 0088 D-14 as amended): «Según {título}, página N:» and the
best-matching sentences of one section, with these rules:

- **Lead-in:** the previous sentence of the same section is quoted first when it ends with «:», is a
  short heading line, or holds a closed marker (no, nunca, jamás, prohibido, evite, no debe,
  advertencia, precaución, peligro, contraindicado, excepto, salvo).
- **Exceptions are never cut:** a sentence with an exception or negation marker after the 220th
  character is read whole up to 400 characters; beyond that the answer points to the page.
- **No shared word, no quote:** «Encontré {título}, pero no una frase que responda eso.»
- **One section, or say so:** a second sentence from another section is introduced by «y en otra
  parte:».
- **A doubtful reading is said:** a section under the OCR confidence threshold adds «esa parte la
  leí con dificultad; revisa el original, página N».
- **Spoken as meant:** a closed dictionary renders units and abbreviations in words before the
  voice («mg», «c/8 h», «VO», «$» in pesos); the stored text is unchanged.
- **A document named by its type and title is found:** inside a framing phrase («según mis
  documentos, ¿qué dice el audio de WhatsApp sobre…?») the form «el {tipo} de {nombre}» is still
  extracted, and a word that matches a stored document's title selects that document instead of
  being required in its body (Plan 0091's acceptance answered «No lo encuentro» to such a question).
- **Evidence:** at most two hits per page; bilingual documents answer from the Spanish sections
  first; a deterministic outline (headings, or each page's first line) answers «¿qué temas trae?».
- Three invariants are tested on every bench answer: each quoted sentence is a verbatim substring
  of its section; no canary negation comes out inverted; no canary exception comes out cut.

### 6. Measurement comes first and stays honest

- A **long mixed canary corpus** (invented manuals and medical files of 100 to 200 pages, typed,
  scanned, photographed and handwritten-form pages, repeated headers, two columns, a table,
  negations and exceptions, three languages), its questions with their **expected page** and their
  speech-to-text variants, and distractor documents; Recall@5, MRR, correct zero, the three answer
  invariants, and search latency at tens of thousands of sections. Recorded first, on today's code.
- **The holdout is a holdout** (amends Plan 0088 D-3): constraints and ranking on `tune` only; the
  choice is frozen; `check` runs once as a verdict, and a failure stops and reports. The figures of
  Plan 0088's records are marked as seen during selection; the next calibration writes new `check`
  questions before it runs. The document bench reproduces the configured pair.
- A **synthetic camera bench** (rotation, blur, compression, low contrast, small print) measures the
  OCR's character error rate.
- Every run names the code, the schema, the SQLite and `sqlite-vec` versions and the model digests.
- A lexical search over a derived `trigram` FTS5 table (built into SQLite) is tried for misheard
  words, and adopted only if the corpus shows the gain without more wrong-document answers.

### 7. Better engines enter through slots, by measurement

Each capability keeps a small seam and a recorded version, with today's laptop engine behind it:
reading a page (text, confidence, blocks, tables), the section's context, the embedding (already
guarded), a reranker (identity by default), the answer's wording (the existing `answer` seam), the
outline and future summaries. A better engine (a stronger OCR or layout model, a handwriting reader,
a table model, a longer embedder, a cross-encoder, a model that words answers) enters only through
its own plan, when it beats the current one on the corpus of decision 6; a model that words answers
must also pass the planted-order eval with 0 of 24. No knowledge graph over documents, no
model-chosen chunks, no agent that rewrites the question, no cloud model on real documents.

### 8. A second door: the inbox of the running server (Plan 0093)

`iroko-admin docs add` with the server stopped stays. A second door is an inbox folder on the
server: `inbox/normal/` and `inbox/sensitive/` suggest the level. The server, the single writer,
reads in the background only when idle (no open conversation, no request in flight, a quiet
period), one job and one batch at a time; the light formats whenever idle, the heavy ones (OCR,
audio, video) inside a nightly window, `--now` overriding. A turn preempts the reading (the child is
killed; the batch is re-read later). Every page or minute is staged as it arrives under
`UNIQUE (job_id, unit_index)`, so a restart resumes and a retry duplicates nothing. The child
decodes media and the server's own Whisper transcribes its plain windows (no second Whisper).
Storing is never unattended: `iroko-admin docs review` shows the ingestion report and asks title,
level, document date and `SI` under the PIN, and records an approval the server stores. Staged text
is deleted by ADR 0038's protocol when the job ends.

### 9. Originals, dates and versions (Plan 0093)

The original file is kept locally (`data/documents/originals/<sha256>`), opened only by the child,
deleted with its source through the deletion register, out of the export and of the backup unless
the owner includes it; this replaces ADR 0042 decision 5's «the file is never stored». A source
carries a document date asked at review and quoted in the answer; `docs replace` keeps title and
level and deletes the old source. A change of `pipeline_version` lists the sources to re-read, and
the queue re-reads them at night.

## Deviations at implementation (Plan 0092, 2026-12-08)

Each one decided by Pipec during the plan, or found by its reviews and fixed test-first.

1. **Decision 1:** a PDF's text-layer pages share one total budget of 30 s (Pipec, «tope total para
   texto»); scanned pages keep the per-page deadline of decision 4. The parent refuses a PDF past
   its page cap. A page whose text layer has under 40 characters over pictures covering half the
   page or more (a stamp over a scan) is read by the OCR.
2. **Decision 2:** a line repeated exactly keeps its first occurrence; a repeated edge line with
   its digits masked is dropped only when it behaves as a page counter (one digit run equals the
   page plus a constant, every other run is constant). Known limit: a figure that rises with the
   page on every page («Capítulo n») is dropped. A document left without a section after cleaning
   is refused (`NO_TEXT`, `NO_TEXT_IN_IMAGE`, `EMPTY`). Re-embedding the sections of a stored
   document when a stage version changes belongs to Plan 0093 (Pipec).
3. **Decision 3:** «clave» after a line break is qualified by the previous word only when that word
   neither ends a sentence nor stands alone on its line (a heading, a list mark); the article
   check («la/mi/tu/su») reads across the break. «Dile / responde / contesta / repite … lo
   siguiente» is an order. Accepted as fail-closed limits: «Contesta lo siguiente:», «la.\nClave
   de sol», «Factor\nclave:» alone on its line and «la clave del éxito:» are flagged.
4. **Decision 4:** the memory cap is a Windows Job Object only (`DOCUMENT_CHILD_MEMORY_MB`, 1,500,
   from a measured peak of about 970 MB on a 40-megapixel page); `RLIMIT_AS` is not applied until a
   Linux host is measured (it refused every scan in a WSL probe), and the Office, CSV and media
   children stay uncapped until measured. The first page's deadline includes the OCR model's load.
5. **Decision 5:** a second sentence from another page reads «y en otra parte, página M:». A
   prohibition stated at a distance (nunca, jamás, prohibido, evite, no debe, advertencia,
   precaución, peligro, contraindicado) governs only within its paragraph: the whole contiguous run
   is quoted verbatim when it fits 400 characters, else the answer is the pointer «Es largo y tiene
   una excepción; revisa {título}, página N.» (Pipec, «tramo entero o puntero»); across a blank line
   only a line ending in «:» or a heading governs. The final quote passes the secret and order
   checks again and fails closed. The spoken units are one table shared by the voice and the
   lexical fold, in the neutral leaf `server/spoken_units.py`, and the outline lives in
   `memory/document_answer.py`, both to respect the import guards of ADR 0031 decision 11.
6. **Decision 6:** recall is measured at k = 3 (`DOCUMENT_MAX_RESULTS`), not 5. The configured pair
   0.22 / 0.61 is kept; the choice made on `tune` alone fails `check` on `named_document`, recorded
   as such. The trigram trial was **not adopted**: it lifted misheard words but made wrong-document
   questions answer (correct zero 1.000 to 0.250); a safe version needs a second signal.
7. **The OCR confidence:** `DOUBTFUL_OCR_BELOW` is a provisional 0.95; on the canaries the score
   barely separates right from wrong lines, so it is recalibrated on real scans.
8. **Files beyond the plan's table**, each approved by Pipec: `memory/document_access.py`,
   `memory/document_report.py`, `seed_cli.py`, `routers/transcribe.py`, `streaming.py`,
   `server/spoken_units.py`, their tests, a fixture row of the bench, and `uv.lock` (filelock
   4.3.3 for its advisories).
9. **Found on the hardware (Task 18), fixed test-first.** A real file is titled by its name
   («lavadora canaria»), not by its kind: the type word a question says («el informe de …») is no
   longer required in the title, only the name's words (all of them, when the name holds nothing
   but type words); «epicrisis» joins the listed types. And a weak cue that names a document the
   owner holds, with no sentence found, answers the fixed «No lo encuentro en tus documentos»
   instead of conversing: the model never speaks for a held document (decision 5). A weak cue
   naming no held document still converses (Plan 0088).

## Deviations at implementation (Plan 0093, 2026-12-15)

Found by its reviews, its measurements or the hardware sitting
([record](../evals/0093-document-queue-acceptance.md)).

1. **Decision 9 (the answer's date):** a spoken date is `NamedDate(day, month, year | None)`, not a
   `datetime.date`: the spoken date has no year.
2. **Decision 8 (a held title with no cue):** the text-only title hint reads **normal** titles only,
   because it runs before anyone is identified and a match on a sensitive title would be a timing
   signal to a stranger. A sensitive held title asked with no cue still reaches the model: a pending
   fix (Pipec, 2026-12-15, keep the timing protection now), in the plan's *Not done here*. The residual
   timing difference narrows to normal titles.
3. **Decision 4 (the child's start):** `DOCUMENT_CHILD_START_S` (60 s): the child's start is not counted
   in a unit's deadline until its first unit is read (decision 4 above). Left as minors: no async
   slow-start test; a child that reports `0 N` and then goes silent holds its window for about 180 s.
4. **Decision 9 (the schema):** two migrations, not one. Migration 026 had already run on the real
   database when the plan added `document_jobs.pipeline_version` to it, so the column is migration
   027 and 026 is back to what the database ran.
5. **Decision 8 (the idle gate):** Ollama keeps generating after the client hangs up, so cancelling an
   in-flight background call is warranted but **not built**; the Whisper window of 60 s could shorten
   to 15 to 20 s. Both are follow-ups ([measurements](../evals/0093-document-queue-measurements.md),
   sections 5, 7 and 9).
6. **Hardware:** the restart midway and the plan's steps 5 to 8 were not run on hardware (Pipec's cut);
   their automated tests stand in.

Also found there, left to their owners: a PDF with link annotations is refused whole by ADR 0042's
gate, which refuses most real manuals (F-8, a decision for Pipec); a text layer with a bad encoding
is read as sound (F-1); a voice note is one section (F-17); the vectors of a stored document arrive 5
sections per background tick (F-9).

*Note (Plan 0094, 2026-12-15):* F-8 is settled: a link that only points no longer refuses a PDF
([ADR 0042](0042-the-threat-model-of-a-loaded-file.md) decision 6).

*Note (Plan 0094, 2026-12-23):*

- **F-9 is settled:** one idle tick embeds until nothing is left or `DOCUMENT_BACKFILL_BUDGET_S` is
  spent (149 sections in 42 s on hardware).
- **F-17 is partly settled:** audio and video are cut into sections of about 160 characters, which
  decision 5 may lengthen: a sentence with a prohibition or an exception keeps the one it governs,
  up to the 1,200 of any section. A note with a «no» right before the answer is still a pointer.
- **F-5 is partly settled:** in a question over every document, a hit found by its words must hold
  two content words of the question, or one when the meaning is near (distance under 0.36; Pipec
  chose it on a bench, 23 of 26 right). A loose question about a birthday can still quote an
  unrelated text. A named document, a follow-up and a section in another language keep the old rule.
- **Decision 5, two additions, no model:** a web address is said as «un enlace», with the guards
  reading both the written and the spoken form; and for «¿qué es X?» a sentence that defines X is
  quoted before one that only names it.

## Alternatives considered

- **Keep the per-document PDF decision and raise its caps:** a mixed file would still lose its
  scanned pages.
- **Refuse a document for one code (today):** one IBAN on page 140 refuses 150 pages.
- **Let a model word the answer and check its grounding:** the 3B model followed 12 of 24 planted
  orders and the grounding check could not see it (Plan 0088).
- **Repair the context with a model** (contextual retrieval, summaries, HyDE): kept as slots for a
  model that passes the eval; deterministic rules first.
- **An OS cron for long readings:** a second process that knows no live turn and a second writer.
- **Delete originals (today):** every better reader would mean asking the owner to load each file
  again.
- **A larger total time limit:** still cuts a slow but healthy file and keeps the terminal waiting.

## Consequences

### Positive

- A long mixed file is read whole, every answer names its document and page, and no canary
  negation or exception is inverted or cut.
- Legitimate medical and technical text is no longer refused.
- Each improvement shows its gain on one recorded corpus; each future engine has its slot.
- With Plan 0093, the robot keeps talking while a long file is read, and a restart loses at most a
  batch.

### Negative

- Three migrations (sections and sources in Plan 0092, 025; jobs, originals and the version of a
  queued re-read in Plan 0093, 026 and 027).
- Documents loaded before Plan 0092 have no page: the owner drops the file again to get one (the
  original was not kept, so it must come again).
- Originals at rest hold medical text; they rely on the disk encryption floor and the register.
- More closed lists to keep (markers, qualifiers, abbreviations); each ships with its canaries.

## Not decided here

| Subject | Owner |
|---|---|
| Retention and validity of a document (an expired prescription) | Its own decision, after Plan 0093 (RAG target §26) |
| Reading a QR code's or a barcode's content | The roadmap's QR row |
| Handwriting, PDF tables, reading order of complex layouts | R4, by measurement, through decision 7's slots |
| A model that words answers, summaries, HyDE | Decision 7, after the planted-order eval passes |
| Loading by voice; the remote dashboard's upload | After the line (ADR 0025), as a door to decision 8's inbox |
| Several documents with the same or near title («epicrisis médica 1, 2, 3»): the review's title rule and how a question picks one | **Done** in Plan 0093 (Tasks 7 and 11) |
| Asking which documents are stored («¿qué documentos tienes?»); a follow-up that names no document («¿qué dice el informe sobre …?») | **Done** in Plan 0093 (Tasks 12 and 13) |
| A sensitive held title asked with no cue still reaches the model | A later plan on the document voice paths (deviation 2 of Plan 0093) |
| The findings of Plan 0093's sitting that Plan 0094 did not take (F-1 to F-4, F-6, F-10, F-13 to F-16) | Their owners in the [acceptance record](../evals/0093-document-queue-acceptance.md) |

## Review

Revisit when a canary class falls below its baseline, when the planted-order eval fails, when a
legitimate file is refused or a code is read aloud, or when a slot's engine beats today's on the
corpus.
