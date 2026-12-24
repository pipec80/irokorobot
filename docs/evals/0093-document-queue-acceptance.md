# Plan 0093 — hardware acceptance (Task 15)

> **Status:** **Accepted** by Pipec (2026-12-15), with the cut below, the six deviations below and
> the findings handed on. Outcomes, times and counts only: no read text, no file name or title of
> Pipec's and no value of a real document. The sitting described its files by kind.

## Setup

- The development laptop (Windows 11, 15.7 GiB of RAM, MX450 2 GiB), branch
  `feat/0093-document-loading-queue` (`just gate` green before the sitting: 11,496 passed, 1
  skipped). The server run by Pipec with `DOCUMENT_QUEUE_ENABLED=true`, Ollama up; the OCR
  (RapidOCR) and PDFium on the CPU; Whisper `medium` on the GPU.
- **Before the sitting:** a backup of the real database (`data/backups/pre-0093-…`: integrity `ok`,
  schema version 26). The measurements of Task 14 are in
  [0093-document-queue-measurements.md](0093-document-queue-measurements.md).
- Pipec's own files, kept out of the repository; the `docs queue | pending | review` commands run
  by Pipec under his PIN.
- **The cut** (Pipec, 2026-12-15, «cierra ahora sin la tanda»): steps 5 to 8 of the plan were not run
  on hardware, nor the restart midway of step 3 (below).

## Step 1 — the database was already at schema 26 (finding F-0)

The real database had already applied migration 026 on 2026-12-14, while the plan had edited 026 in
place afterwards (the column `document_jobs.pipeline_version`), and the runner skips an applied
version. **Fixed before going on:** migration 027 adds the column; 026 is back to the bytes the real
database ran; a copy of the backup migrates to version 27 with a schema identical to a fresh 001 to
027 (commit `20fc8ff0`). The real database reached 27 before the first logged start (no log line says
who applied it; its row counts against the backup differ only by that day's turn activity); integrity
`ok`. The server then started with «Schema up-to-date (version 27)» and «Document queue started».

## Steps

| # | What was run | Expected | Outcome |
|---|---|---|---|
| 1 | Backup, then the server started with the queue on | migration applied, queue started | **Pass, after F-0** (above) |
| 2 | A short typed PDF (12 pages) dropped in `inbox/normal/` while the robot was up | read between turns; `docs pending`, `docs review`; stored; asked by voice | **Pass.** Taken about 3 minutes after the last turn (the open conversation segment closes after 180 s of silence, and only then does the queue take a file); read in 6 s between turns; `docs pending` and `docs review` (the title suggested from the file name, no date suggested: the text had none); stored (source 23); asked by voice with «según mis documentos»: answered with its title and page. The first tries missed because the speech-to-text heard an invented proper noun as a common surname (F-4), not because of the queue |
| 3 | A long scan, a restart midway, the night window | part read with `--now`, resumed after a restart, stored | **Changed, with Pipec's agreement; restart not run.** (a) A 10-page PDF with a bad embedded text layer went to the light lane (read in 0.9 s, «10 with text, 0 doubtful»), was approved and stored as a sensitive document (source 24); its text has swapped glyphs (F-1). (b) An 87-page technical manual (20 MB after being re-saved through a printer to drop its links; F-8) entered the light lane, found after 10 pages (36 s) that it needed the OCR, moved to the heavy lane; `docs queue --now` read the rest; about 6 minutes in all, 0 failures; report «58 text, 29 OCR, 0 empty, 11 doubtful», 105 sections; approved and stored (source 25). The restart midway was **not done**: the read finished before the restart; it stays covered by the interruption tests. The original manual, with its links, was **refused** in 0.25 s («Este PDF trae enlaces, firmas, adjuntos o acciones; no lo abro.», ADR 0042): F-8 |
| 4 | A voice note already stored by an earlier plan, dropped again | recognised as a re-read; transcribed; reviewed with `--rereads`; stored | **Pass.** Recognised on intake as a re-read (`reread`, audio, heavy lane); `docs queue --now` transcribed it in 22 s; `docs review --rereads` approved it; stored as source 26 with the document count unchanged (the old source replaced); integrity `ok`. Asked by voice with its title: found, but answered with the fixed «Es largo y tiene una excepción; revisa …» because the whole note is one section (F-17) |
| 5 | The PDFs stored before Plan 0092, dropped again | re-reads with pages | **Not run.** Pipec no longer has the originals. Step 4 proved the re-read path on a voice note; the page of a re-read PDF is covered by the integration tests |
| 6 | Three alike titles; «¿qué documentos tienes?» alone and with a second face; a follow-up that names no document; a held title with no cue | the answers of Tasks 11 to 13 | **Not run.** Covered by the unit and integration tests, and by the end-to-end chain of the final review with real pieces |
| 7 | The first turn after a start with the diary's backlog | its time against the 143 s of Plan 0092's sitting | **Not run live.** Measured in the measurements record, section 9: 15.5 s with the gate against 83.1 s without it, no diary call begun inside the quiet period |
| 8 | A batch with a «(1)» duplicate and a «- copia» version, `docs review --all` | duplicate refused, version asked, the rest approved with one `SI` | **Not run.** Covered by the tests of Tasks 7 and 8 |

### Behaviours confirmed live

- `docs pending`, `docs review` and `docs queue --now` work while the server runs; the «server stopped»
  text of the command descriptions is a convention, not a check.
- The queue waits while the free memory is under `DOCUMENT_QUEUE_MIN_FREE_MB` (2,500 MB): the line
  «Document queue: memory_low» was seen at the start and again (F-6).
- The vectors of a stored document arrive 5 sections per 120 s tick: the 105 sections of the manual
  needed about 40 minutes, and the lexical route found it at once (F-9, F-7).
- Of 24 question turns, 9 took the document route (all searched, none failed), 12 went to the model
  because the cue was not «según mis documentos / mis papeles» (F-12, F-18), and 3 were unclear or cut
  short (F-15).

## Deviations from the plan

1. **Task 11:** the spoken date is `NamedDate(day, month, year | None)`, not `datetime.date`: the
   spoken date has no year.
2. **Task 13:** the held-title hint reads **normal** titles only (fix 13b), because it runs before
   anyone is identified and a match on a sensitive title would be a timing signal to a stranger. A
   sensitive held title asked with no cue still goes to the model: a documented pending fix (the last
   row of the plan's *Not done here*). The timing residual S1 of the security review is narrowed to
   normal titles.
3. **Task 14d (Pipec, 2026-12-15):** `DOCUMENT_CHILD_START_S` (60 s): the child's start is not counted
   in a unit's deadline until its first unit is read. Minors left: no async slow-start test; a child
   that reports `0 N` and then goes silent holds its window for about 180 s.
4. **Migration 027** (`document_jobs.pipeline_version`) instead of editing 026, because the real
   database had already run 026 (F-0).
5. **D-29:** Ollama keeps generating after a hang-up, so the cancel of an in-flight background call
   is warranted (measurement 7) but **not built**; the Whisper window `document_media._WINDOW_S` (60 s)
   could shorten to 15 to 20 s (measurement 5). Both are follow-ups.
6. **Hardware:** the restart midway of step 3 and steps 5, 6, 7 (live) and 8 were not run on hardware
   (Pipec's cut).

## Findings of the sitting

Outcomes only. The last column says where the fix belongs.

| # | Finding | Owner |
|---|---|---|
| F-0 | The real database had already run migration 026 when the plan edited it in place | **Fixed in 0093** (migration 027) |
| F-1 | A PDF whose embedded text layer has a bad encoding (accented vowels and the «ñ» replaced by other glyphs) is read as «10 with text, 0 doubtful» and goes to the light lane; the lexical search then misses words with a tilde. `_credible` does not detect it | Plan 0092's zone (extraction quality): detect the swapped-glyph pattern, or compare the layer with the OCR of one page |
| F-2 | `docs review` with no job number asks the PIN first and only then says the number is missing (it costs a PIN attempt) | A small fix in the queue's CLI: check the arguments before the PIN |
| F-3 | The console line of a document job does not name its format, lane, level or units (only the structured event does) | A small fix in the queue: «job N: format, lane, level, units», never a title or a file name |
| F-4 | The speech-to-text turns an invented proper noun of a document into a common surname | STT: feed the titles and terms of the stored documents to the hotwords (an idea, outside 0093) |
| F-5 | A generic question («the last voice note», «who was the guest at the birthday») quotes an unrelated, hard-to-read document on one shared word | Plan 0088's retrieval (a loose match) |
| F-6 | The queue shows `memory_low` often: the free memory is under the 2,500 MB floor while the models and other programs are open (the queue waits, by design) | Pipec and the measurement: decide the floor, or count how often it holds |
| F-7 | After a store, the vectors arrive minutes later; until then only the lexical route finds the document | The background job, with F-9 |
| F-8 | **A real-use blocker.** The 87-page technical manual was refused in 0.25 s because the PDF carries link annotations; most real manuals carry URL links, so the rule refuses typical documents | **Product decision for Pipec** (an ADR 0042 change: ignore link annotations but keep refusing Launch, JavaScript, embedded files and open actions?). The workaround used: re-save the PDF through a printer |
| F-9 | The vectors of a stored document arrive 5 sections per conversation-job tick (every 120 s): 105 sections need about 40 minutes | The background job: a larger batch per tick for documents, or loop until empty while idle |
| F-10 | Console noise: every embedding request prints an INFO line of `httpx` (hundreds at a store and per backfill tick) | A small fix: the `httpx` logger to WARNING |
| F-11 | A refused job (active content) cannot be run again through the review without altering the file by hand | Product decision with F-8 |
| F-12 | «Según mi documentación» is not a document cue (only «mis documentos» / «mis papeles»): the 4B model answers from its own knowledge, opens with «Según tu documentación…» and invents figures (a trust risk) | Plan 0088 / ADR 0040: widen the cue list; and/or forbid that opener when no document was read |
| F-13 | A clip of noise only was transcribed as 223 inverted exclamation marks and sent to the model | STT: reject junk output (a repetition or entropy check) |
| F-14 | A count question («how many GPIO pins») returned a nearby passage, not an answer; the semantic route saw 20 of 105 sections at that time | Plan 0088 (retrieval) and F-9 |
| F-15 | A turn cut short by the voice detector («Según mis documentos.» with no question) read no document, and the model continued the earlier answer | Robot VAD: `VAD_SILENCE_MS` 1200 is short for a thinking pause |
| F-16 | House noise makes empty-transcript and «no te entendí» turns; each counts as activity for the idle gate, so the queue waits (the owner had to switch the robot off to let it read) | The idle gate (0093's follow-up): do not reset the quiet period on an empty or unclear turn |
| F-17 | A voice note of two 60-second windows is stored as one section: any question about it gets the fixed «Es largo y tiene una excepción; revisa …», so a note can never be read aloud | Plan 0092's zone (sections): cut audio into short sections, per window or per sentence group |
| F-18 | A vague command-like sentence with «mi documento» in the singular goes to the model, which answers as if it could act («Entendido. Solo mantendré…») | Plan 0088 / ADR 0040, with F-12 |

## Follow-ups

Nothing here is a new plan; each waits for its owner above.

1. **Pipec's decision (F-8, F-11):** what ADR 0042 refuses in a PDF's annotations. Until then a real
   manual with links is loaded after being re-saved through a printer.
2. **The cue list and the free path (F-12, F-18, F-5, F-14):** Plan 0088's cue words and the
   retrieval's looseness; the model's «Según tu documentación…» with no document is the trust risk to
   close first.
3. **Reading (F-1, F-17):** a swapped-glyph detector for a text layer, and short sections for audio.
4. **The vectors of a stored document (F-9, F-7):** a larger batch per tick for documents.
5. **Small fixes of the queue:** the arguments before the PIN (F-2), the job's console line (F-3), the
   `httpx` log level (F-10), the quiet period not reset by an empty turn (F-16). Done by
   [Plan 0095](../plans/open/0095-small-fixes-of-the-0093-sitting.md) on 2026-12-23.
6. **Measured, not built:** the cancel of an in-flight background Ollama call (D-29, measurement 7);
   a Whisper window of 15 to 20 s (measurement 5); a count of how often the memory floor holds the
   queue (F-6).
7. **Sensitive held title with no cue:** the pending fix of deviation 2.
8. **Not run on hardware:** the restart midway, a re-read PDF with its pages, the alike titles and the
   listing by voice, the follow-up, the first turn after a start, a batch with a duplicate and a
   version. Each has automated tests; a later sitting can run them.
9. **The operator manual:** say that the queue takes a file only after the open conversation segment
   closes (180 s of silence), and that `docs pending | review | queue --now` work with the server up.
10. **The speech-to-text hotwords (F-4):** an STT idea outside the plan. The junk transcript filter
    (F-13) was done by Plan 0095 for a transcript with no word at all.

## Verification

- Changes made with their tests first, except the start allowance of Task 14d, whose tests were
  written with the fix (its review noted it); `just gate` green on the branch before the sitting
  (11,496 passed, 1 skipped; the slow tests: 31 passed), after the measurements, the fix of Task 14d
  and migration 027.
- The measurements record: [0093-document-queue-measurements.md](0093-document-queue-measurements.md).
