# 0093 — The document loading queue: drop a file, read it when idle or at night, review it, ask about it

> **Status:** **Completed** (closed 2026-12-15): accepted by Pipec on real hardware with his cut
> (steps 5 to 8 and the restart midway were not run there) and six deviations;
> [record](../../evals/0093-document-queue-acceptance.md),
> [measurements](../../evals/0093-document-queue-measurements.md). Was `Ready` on 2026-12-08,
> written the same day; Pipec answered decisions D-21 to
> D-31 with every recommended option («Acepto todas»), then added D-32 and D-33 (a batch reviewed
> at once, the names of copies and versions) and kept the inbox at two folders. Decisions D-1 to
> D-20 of ADR 0043's design
> draft were answered on 2026-11-30 and are not reopened. Executed on
> `feat/0093-document-loading-queue`, one PR.
>
> **Source:** [ADR 0043](../../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
> decisions 8 and 9 (`Accepted` when this plan closed; it delivers them), its design draft of 2026-11-30
> (workstreams W4 and W5 and its findings register), and the hand-offs of Plan 0092's hardware
> session ([record](../../evals/0092-document-quality-acceptance.md), step 3 and the cut of step 4).
> Second half of row **9d** of the
> [path](../../roadmap/cognitive-roadmap.md#closing-path-of-conversational-memory); row **9c** comes
> after it.
>
> **Goal.** Pipec drops a file into a folder of the running server and, without stopping the robot,
> can later ask about it by voice: light files are read between turns, heavy ones (OCR, audio,
> video) at night, a restart loses at most one batch, nothing is stored without his review under
> the PIN, the original is kept so a better reader can read it again, and the documents stored
> before Plan 0092 can be read again to get their pages. Along the way, the voice side learns the
> four things the 0092 sitting missed: telling alike titles apart, listing what is stored, a
> follow-up that names no document, and a held document named without a cue.

## Executive summary (for Pipec, 2026-12-08)

**Why.** The queue exists to feed the RAG: many files of one kind (manuals, medical files, a set
for one purpose) loaded in order, read whole, and answered with their page.

**The problem.**

1. Loading a document stops the robot: the only door is `iroko-admin docs add` with the server
   stopped, and the 750-page scan took 67 minutes.
2. A cut reading loses everything: the child hands its pages over only at the end.
3. The original file is not kept: a better reader means asking for every file again, and the
   documents stored before Plan 0092 have no page for that reason.
4. The 0092 sitting found five gaps in the questions: alike titles («… 1, 2, 3») with no way to
   pick one; «¿qué documentos tienes?» answered by the model, which denies having files; «¿y qué
   dice el informe sobre …?» sent to the model; a held document named without the cue lets the
   model invent; the first turn after a start waited 143 s behind the diary's Ollama call.
5. Real file sets carry copies and versions with one base name («informe (1)», «informe -
   copia», «informe 2»), and reviewing two hundred files one by one is not workable.

**The solution, in steps.**

1. Pipec drops the file in `data/documents/inbox/normal/` or `inbox/sensitive/` (two folders, no
   subfolders); the folder suggests the level.
2. The server takes it while nobody is talking, runs the usual gate and queues it.
3. It reads without getting in the way: light files between turns; heavy ones (scans, audio,
   video) from 01:00 to 06:00 or on demand; in batches of 10 pages, each page staged as it
   arrives; a turn stops the reading and a restart resumes it.
4. Pipec reviews under the PIN: `docs review` shows the report and asks the title (from the file
   name, never repeated), the level, the document date and `SI`. Nothing is stored without it.
   `docs review --all` approves a whole batch with one PIN and one `SI`; the doubtful ones are
   left out and listed. A copy's marks («(1)», «- copia») are read as one base name: the same
   content is a refused duplicate, a different one asks «¿versión nueva? (reemplazar / guardar
   aparte)».
5. The server stores the document and keeps its original, deleted together with the document.
6. Questions answer with the title, the date and the page.
7. The 0092 gaps: a number or a date picks one of the alike titles (otherwise the best one, said
   by name); a fixed answer to «¿qué documentos tienes?»; a follow-up uses the last document
   asked; a held title never reaches the model; the background jobs wait a quiet period after a
   start.
8. Reading again: an older file dropped again is re-read and gets its pages; a change of the
   reader re-reads from the originals.

**What is not touched.** The model inventing with no document involved (row 9c or its own plan);
a spoken «terminé de leer», `/health` and a web upload (later); a document's validity, the
doubtful-OCR threshold and the scan's repeated header (their own decision or plan); subfolders in
the inbox; a knowledge set per use case (its own ADR after this plan); new formats, new models,
the API and the robot.

**Where new fronts could open.** Two writers (the CLI only records the approval; the server
stores; tested); a background reading slowing a turn (measured; a turn always cuts it); medical
text at rest (staged text and originals, deleted with their job or source; byte-level test); the
shared idle rule touches the diary job (D-29), outside the documents, the most likely place for a
surprise.

> **For agentic workers:** if the status above does not say `Ready`, stop. Read `CLAUDE.md`,
> `AGENTS.md` and every file of `.claude/rules/` in full first. REQUIRED SUB-SKILLS:
> `superpowers:executing-plans` (or `superpowers:subagent-driven-development` for the parallel
> tasks), `superpowers:test-driven-development` for every task, `security-threat-model` for Tasks
> 2, 7 and 8, `superpowers:verification-before-completion`, `superpowers:requesting-code-review`
> and `superpowers:receiving-code-review` for Task 14, `superpowers:finishing-a-development-branch`.
> **Models (Pipec, 2026-11-30):** implementers and `test-engineer` on `sonnet`; `security-auditor`,
> `architect-reviewer` and `database-architect` on `opus` with effort `medium`; the final review on
> `opus` with effort `high`. Every reviewer's finding needs a reproducible probe (input, observed
> output, file and line); reviewers never edit or commit; the executor checks every finding against
> the code. **Pipec's rules win over the skills:** one plain branch from `main`
> (`feat/0093-document-loading-queue`), never a git worktree; one commit per task; every test seen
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
(this plan's spec: decisions 8 and 9, and the deviations of Plan 0092, above all 2 and 9);
[ADR 0042](../../adr/0042-the-threat-model-of-a-loaded-file.md) (the gate, the child, decision 5 that
this plan replaces); [ADR 0034](../../adr/0034-documents-and-reading-through-the-camera.md) (decision 1
and deviations 1 and 12); [ADR 0038](../../adr/0038-the-memory-engines-storage-foundation.md)
(idempotent jobs, the deletion protocol, the cheapest schema change);
[ADR 0011](../../adr/0011-sqlite-transaction-ownership.md) (the single writer) and
[ADR 0027](../../adr/0027-conversation-record-and-the-diary.md) (the background job and its
«no open conversation» rule, Plan 0076 D-9);
[ADR 0020](../../adr/0020-authorized-actor-in-the-conversation.md) (the session slot rules the
follow-up slot copies); [ADR 0041](../../adr/0041-reading-and-explaining-a-paper.md) (the paper slot,
the model for the follow-up slot); [ADR 0025](../../adr/0025-remote-administration-backup-updates-and-telemetry.md)
(the local administration and its future loopback page); the
[data dictionary](../../architecture/data-dictionary.md);
[Plan 0092](../completed/0092-document-reading-quality.md) and its
[hardware record](../../evals/0092-document-quality-acceptance.md).

## What the code does today (verified 2026-12-08 on `main` at `ce5f2dc`)

Task 0 re-verifies each item on `main`; a false item stops the plan.

1. **One door.** `iroko-admin docs add | list | remove` (`admin_cli._add_docs_parser`,
   `memory/admin_docs.py`) under the PIN, one audit row per attempt. The «server stopped» rule is a
   convention of the CLI's description, not a check. The title is the file's stem with `_` and `-`
   as spaces (`admin_docs._title`), or `--title`; the level is `--level` or asked. A file whose
   SHA-256 is already stored is refused («Ese archivo ya está guardado como documento.»).
2. **All or nothing.** `document_extract.extract_text` runs the child with a synchronous
   `subprocess.Popen` over the whole file and returns every page at the end; nothing is staged, so
   a kill loses every page read (M10 is open: inside the server this call would block the loop).
3. **The original is not kept** (ADR 0042 decision 5). A source has no document date and titles are
   not unique; `docs add` of three files named «epicrisis médica 1, 2, 3» stores three titles whose
   content words differ only by a digit.
4. **Versions are recorded, never acted on.** `document_store.current_pipeline_version()` is
   `extractor=pages-v2;chunker=sections-v2;contextualizer=header-v1;embedding=<model>`;
   `sources_with_other_pipeline()` lists the sources of any other version (the pre-0092 ones say
   `legacy`) and nothing calls it. The background job re-embeds a section only when the embedding
   model changed (`_SECTIONS_TO_EMBED_SQL`); a contextualizer change re-embeds nothing (ADR 0043
   deviation 2 handed that to this plan).
5. **The background job.** `memory/conversation_jobs.run_once` runs at start-up and then every
   `CONVERSATION_JOB_INTERVAL_S` (120 s); it skips only when `has_open_record()`. At start-up no
   record is open, so the diary's backlog goes to Ollama at once; a turn that arrives meanwhile
   waits for it (the 0092 sitting measured 143 s with 1 GB free). The job also backfills the vectors
   of document sections (`_sections`). **No counter of requests in flight exists** in the server.
6. **The cue grammar** (`cognition/document_cues.py`) needs «{tipo} de/del {nombre}» or the
   framing «según / busca en mis documentos»: «¿y qué dice el informe sobre la dosis?» (a type with
   no name) and «¿qué documentos tienes?» are no cue and go to the model; a free sentence that
   names a stored title with no cue («sobre la epicrisis, …») goes to the model, which invented
   medical facts on hardware.
7. **A slot to copy.** `memory/reading_offer.py` holds the camera's paper bound to the person
   identified on the reading turn, ended by another identified person, `WORKING_MEMORY_IDLE_SECONDS`
   of silence, a new reading or a restart; an unknown turn neither reads nor extends it.
8. **The real database** holds the documents of Plans 0088 to 0092 at schema version 25 (counts in
   the 0092 record: the 750-page scan among them, 1,430 sections). Every source stored before Plan
   0092 has `pipeline_version = 'legacy'` and no page; no original of any source exists.

## Dependencies

| Depends on | State | Why |
|---|---|---|
| Plan 0092 merged (PR #325) | Done, `main` at `ce5f2dc` | The per-page reader, its deadline and memory cap, migration 025 (pages, `pipeline_version`), the ingestion report |
| ADR 0043 decisions 1 to 7 | `Accepted` | The reading and answer rules this plan reuses unchanged |
| ADR 0043 decisions 8 and 9 | `Proposed` | This plan's spec; accepted when it closes |
| The server's Whisper `medium` on the GPU and Ollama's embedding model | Running today (ADR 0023, ADR 0031) | Task 6 transcribes queued media; the background job embeds the stored sections. **No new model** |
| Pipec's real files of the documents stored before 0092 | Only those he still has | Task 10 can re-read only a file dropped again |
| `docs/architecture/model-candidates.md` | Untracked on `main` | Pipec (2026-12-08, R0.1): tracked, unchanged, in the PR of the next plan; it goes in the PR that adds this plan |
| Row **9c** (the answer with context) | Unplanned | Comes **after** this plan; it takes the free-path invention left out here |

## Pipec's decisions already taken (2026-11-30)

| Id | Decision | Task |
|---|---|---|
| D-1 | `docs review` records the approval; the running server stores | 7, 8 |
| D-2 | The child decodes media; the server's own Whisper transcribes it (no second Whisper) | 6 |
| D-3 | `inbox/normal/` and `inbox/sensitive/` suggest the level, confirmed at review | 2, 7 |
| D-4 | Over the section cap: refuse early (projected after each batch) | 4 |
| D-5 | Reporting: `docs queue` and logs first; `/health` and a spoken notice later | 7 |
| D-6, D-12 | The original is kept in `originals/<sha256>`, opened only by the child, deleted with its source through the register, out of the export and of the backup | 8, 9 |
| D-8 | Quiet 120 s, pause 5 s, batch 10 pages or 5 minutes, review 14 days: starting values, measured | 3, 5, 15 |
| D-10 | The heavy lane's window `01:00-06:00`, `--now` overriding | 5 |
| D-14 | A document date asked at review and quoted; `docs replace` keeps title and level | 7, 9, 11 |

## Pipec's hardware gaps, weighed

| Gap (0092 sitting) | In this plan? | Where, or why not |
|---|---|---|
| Titles alike («epicrisis médica 1, 2, 3») and how a question picks one | **Yes** | Task 7 (the review's title rule, from the file name: «la relación entre el nombre del archivo y el procesamiento») and Task 11 (a number or a date in the question picks one; otherwise the best section among them, said with its title and date). D-25 |
| «¿Qué documentos tienes?» | **Yes** | Task 12: a closed cue answered by a fixed template, no model, under the same access rule as a document read. D-26 |
| A follow-up that names no document («¿y qué dice el informe sobre …?») | **Yes** | Task 13: a last-document slot shaped like the paper slot, closed forms only. D-27 |
| Free-word questions that let the model invent | **Partly** | Task 13 takes the narrow, document-shaped part: a question that names a **held** title with no cue goes to the document path (answered from it or «No lo encuentro en tus documentos»), never to the model (D-28). **Left out:** the model inventing medical facts about a person on the free path when no document is named. That is the model path's grounding, not a document rule; it needs its own measured guard (the `claim_guard` pattern) and belongs with row **9c** (the answer with context) or its own plan. Recorded in *Not done here* |
| The first turn waiting behind a background Ollama job | **Yes, the shared part** | Task 3: one idle gate for the queue **and** the conversation job, with a quiet period after start-up, so neither starts a model call in the first seconds of the server's life or right after a turn. Cancelling a background Ollama call already in flight is **measured** in Task 3 and adopted only if Ollama is shown to stop generating when the client goes away (D-29) |
| Reloading the documents stored before 0092 | **Yes** | Task 10: dropping the same file again in the inbox is recognised by its SHA-256 as a re-read of that source (no original was kept, so the file must come again). D-24 |
| The inbox's place, hierarchy and the order from «dejo el archivo» to «lo puedo consultar» | **Yes** | *The flow* below and Task 2. D-21 |

## The flow, from «dejo el archivo» to «lo puedo consultar»

All under one setting, `DOCUMENTS_DIR` (default `data/documents/`, inside the already ignored
`data/`; D-21):

```text
data/documents/
├── inbox/
│   ├── normal/       ← Pipec copies a file here (SSH/scp): suggested level normal
│   └── sensitive/    ← or here: suggested level sensitive
├── queue/<job_id>/   ← the server moves it here on intake (atomic rename); nobody else writes
└── originals/<sha256>← after the store: the kept original, opened only by the child
```

1. **Drop.** Pipec copies `informe_canario_1.pdf` into `inbox/sensitive/`. Files starting with
   `~$` or `.` are ignored; a file is taken only when its size and modification time are equal on
   two polls and it opens for exclusive read.
2. **Intake** (one file per tick, only when idle): rename into `queue/<job_id>/`; SHA-256 against
   the stored sources and the live jobs (a match with a stored source of another
   `pipeline_version` is a **re-read**, D-24; with the current one, a refused duplicate);
   `check_file` (ADR 0042's gate); the **lane** from the gate's answer: light (text, CSV, Word,
   Excel, a text-layer PDF, one photograph) or heavy (a PDF with pages to OCR, audio, video). Job
   `queued`.
3. **Reading.** The light lane whenever the server is idle; the heavy lane only inside
   `DOCUMENT_QUEUE_WINDOW` (`01:00-06:00`) and idle, or at once with
   `iroko-admin docs queue --now <job>`. One job and one batch at a time (10 pages or 5 minutes);
   every page or minute is staged as it arrives; a turn kills the child and the batch is read again
   later. Job `read`.
4. **Review.** `iroko-admin docs pending` lists the read jobs (counts only). `docs review <job>`,
   under the PIN, shows the ingestion report and the preview, and asks the **title** (suggested
   from the file name, unique), the **level** (suggested by the folder), the **document date**
   (suggested from the first pages) and `SI`. It records an approval; nothing more.
5. **Store.** The server, at its next idle tick, stores the approved job with today's writer and
   audit row, moves the file to `originals/<sha256>`, and deletes the staged text and the job's
   folder (ADR 0038's protocol). The vectors follow in the background job, as today.
6. **Ask.** «Según mis documentos, ¿qué dice el informe canario sobre la dosis?» → «Según informe
   canario 1, del 3 de marzo de 2026, página 2: …».

A refused job (intake, reading or review) deletes its file and staged text (D-22) and leaves its
closed reason in `docs queue` and in the audit. A job not reviewed in 14 days is cancelled the
same way.

## Pipec's decisions of this plan (D-21 to D-31, answered 2026-12-08: «Acepto todas»)

Every decision takes its *recommended* option, and the plan is written for it; the alternatives
stay listed as the record of what was weighed.

1. **D-21 The folder.** (a) One setting `DOCUMENTS_DIR` (default `data/documents/`) with the fixed
   subfolders above — *recommended*: one place, already outside git and already the server's
   data; (b) the inbox in a separate folder of its own setting (for example a shared folder), the
   rest under `data/`.
2. **D-22 A refused file.** (a) Deleted from the queue, with its closed reason in `docs queue` and
   in the audit — *recommended*: Pipec keeps his own copy, and a refused file can hold medical text;
   (b) moved to `data/documents/refused/` and kept until `docs cancel`.
3. **D-23 Approving a re-read.** (a) Every re-read waits in `docs pending`; `docs review --rereads`
   shows each one's change in counts (pages, sections, doubtful pages) and one `SI` under the PIN
   approves them all — *recommended*: storing is never unattended (ADR 0043 decision 8), at the
   cost of one command; (b) a `normal` document switches by itself with an audit row and only a
   `sensitive` one asks (the draft's alternative).
4. **D-24 The documents stored before Plan 0092.** (a) The same file dropped again in the inbox is
   recognised by its SHA-256 as a re-read of its source: title and level kept, the date asked, the
   old sections replaced through the register, the original kept from then on — *recommended*;
   (b) only by `docs replace <id> <file>`, by hand. Either way a source whose file Pipec no longer
   has keeps no page.
5. **D-25 Titles alike.** (a) At review a title is unique for the owner (compared folded); a
   suggested title that collides is offered with its date («epicrisis médica, 3 de marzo de
   2026») or Pipec types another. A question picks one by a number or a date it says («la
   epicrisis 2», «la del 3 de marzo»); with neither, the answer comes from the best section among
   the alike ones and says which: «Tengo tres con ese nombre; según epicrisis médica 2, del …,
   página N: …» — *recommended*: no dialogue state; (b) the robot asks «¿Cuál de las tres?» and
   waits one turn (a pending-choice slot); (c) only the review's rule, the question unchanged.
6. **D-26 «¿Qué documentos tienes?»** (a) The count and up to five titles, most recent first,
   then «y N más; pregúntame por un nombre o un tema»; a `sensitive` title only with the owner alone
   in view, otherwise counted nowhere (as today's read: nothing tells that one exists) —
   *recommended*; (b) the count by voice, the titles only in `iroko-admin docs list`.
7. **D-27 A follow-up that names no document.** (a) A last-document slot: the document of the last
   document answer, bound to the person identified on that turn, ended by another identified
   person, `WORKING_MEMORY_IDLE_SECONDS` of silence, another document answer or a restart; it
   resolves only closed forms: «¿y qué dice (el|la) {tipo} sobre …?», «¿y qué dice (ahí|eso) sobre
   …?», «¿y qué más dice sobre …?» — *recommended*; (b) also a bare «¿y sobre …?» while the slot
   lives (more natural, more false hits on ordinary talk).
8. **D-28 A held title named with no cue.** (a) A question (interrogative form) that holds every
   content word of a held title, other than the type words, is a weak document cue: answered from
   that document or «No lo encuentro en tus documentos», never by the model (deviation 9's rule,
   reached without the cue) — *recommended*; (b) leave the free path as it is until the model-path
   guard of row 9c.
9. **D-29 The background model call and the first turn.** (a) One idle gate for the queue and the
   conversation job: no request in flight, no open conversation, and `DOCUMENT_QUEUE_QUIET_S` since
   the last turn **or since start-up**; plus a measurement of cancelling an in-flight background
   Ollama call when a turn starts, adopted only if Ollama stops generating — *recommended*; (b) the
   queue's own gate only, the diary job left as it is.
10. **D-30 The document date.** (a) Suggested at review from a deterministic date pattern on the
    first two pages («3 de marzo de 2026», «03/03/2026», «03-03-2026»), Enter accepts it, a typed
    date replaces it, «sin fecha» is allowed — *recommended*; (b) always typed, no suggestion.
11. **D-31 Originals in the export.** (a) Never in this plan: the export stays text and rows, the
    backup stays the database copy; including originals is a later flag with its own trigger —
    *recommended* (YAGNI; D-12 already keeps them out by default); (b) build
    `iroko-admin export … --with-originals` now.

**Added by Pipec after reading the executive summary (2026-12-08).** The point of the queue is
to feed the RAG with ordered sets of files (many PDFs of one kind loaded at once), and real file
sets carry copies and versions with the same base name.

12. **D-32 A whole batch reviewed at once.** `iroko-admin docs review --all` shows one table of
    the read jobs (counts per file, the title from the file name, the level from the folder, the
    suggested date or «sin fecha») and asks one PIN and one `SI` for all of them. A job with a
    title collision, a version candidate (D-33), a near-duplicate or a refusal is left out of the
    batch and listed for review one by one. Storing is still never unattended (ADR 0043 decision
    8): the batch is approved by the owner, only in one step.
13. **D-33 Names of copies and versions.** `document_titles` reads a file name's **base** without
    the copy marks that Windows and people add: «informe (1)», «informe - copia», «informe - copia
    (2)», «Copia de informe», «informe - Copy». The same content is already a refused duplicate
    (SHA-256). A different content whose base equals a stored title, or whose text is a
    near-duplicate of a stored source, is a **version candidate**: the review asks «¿Es una versión
    nueva de [id] {título}? (reemplazar / guardar aparte)»; *reemplazar* replaces it exactly as
    `docs replace` does (title and level kept, the old one deleted through the register),
    *guardar aparte* stores it under a title with a number or its date, so a question can pick it
    (D-25).
14. **The inbox stays two folders (Pipec).** `inbox/normal/` and `inbox/sensitive/` only, as
    D-3 and D-21 say; a subfolder is ignored, since a tree of folders would disorder more than it
    orders. A **knowledge set per use case** (every file about one illness for a carer, every comic
    for a fan) is not a personal document: it changes what a document is, who may read it in the
    family profile and the laptop's scale limits, so it is its own ADR after this plan (*Not done
    here*).

## Global constraints

- The API contract and the robot are unchanged. No route is added: the inbox is a folder, the
  review is `iroko-admin` on the machine (ADR 0025). The answer path calls no model; the 24 planted
  orders stay at 0 followed.
- The server is the single writer (ADR 0011). `iroko-admin docs queue | pending | review | cancel`
  are the only admin commands that run **with the server up**, and they write one approval or one
  cancel row (and its audit row) in one short transaction under WAL and `busy_timeout`; `docs add`,
  `replace` and `remove` keep the server stopped.
- Every parser still runs in the child (ADR 0042); nothing is executed, followed or decoded; the
  child opens an original only by path, never the server.
- Staged text lives only in `document_job_units` until the job ends; it is never searched,
  exported or logged, and it is deleted by ADR 0038's protocol (the byte-level test) on store,
  refusal, cancel or expiry.
- The audio windows a media job hands to Whisper are WAV, 16 kHz, mono, int16 (the audio contract),
  documented in every function that touches them.
- `DOCUMENT_QUEUE_ENABLED` defaults to `false`; with it off the server is byte-identical to today
  except the shared idle gate of Task 3 (D-29).
- One migration (026), new tables plus `ADD COLUMN` only.
- Invented canaries only; Pipec's files stay out; records hold outcomes only.

## Review focus

1. **Never two writers:** the CLI writes an approval or a cancel and nothing else; the store, the
   staging and the deletion happen in the server.
2. **A turn always wins:** a request arriving during a batch is answered within the measured bound;
   the child is gone within a measured time; the diary job never starts a model call in the quiet
   period after start-up.
3. **Nothing staged survives:** a refused, cancelled, expired or stored job leaves no staged text in
   the database file or its WAL, and no file in `queue/`.
4. **Resumable and idempotent:** a reading killed at unit *k* and resumed gives the same text as an
   uninterrupted one; a batch run twice leaves no duplicate unit; a re-read run twice changes nothing
   the second time.
5. **The access rule holds on the new voice paths:** the listing, the follow-up and the held-title
   cue read nothing a document question could not read (a `sensitive` title only with the owner
   alone in view), and each logs counts only.

## Parallel work

| Can run at the same time | Files | Must wait for |
|---|---|---|
| Task 3 (the idle gate) | `server/idle_gate.py`, `main.py` (middleware), `memory/conversation_jobs.py`, their tests | Task 0 |
| Task 11 (alike titles, the date in the answer) | `memory/document_answer.py`, `memory/document_search.py`, `cognition/document_cues.py` | Task 1 |
| Task 12 (the listing) | `cognition/document_cues.py` (the listing cue only), `memory/document_access.py`, `cognition/response_plan.py` | Task 0 |

Tasks 2, 4, 5, 6, 7, 8 share the job repository and run in order. Each worker writes only its
task's files; the executor wires and makes every commit, in task order.

## Interfaces between tasks

The names each task produces and the later tasks consume. An implementer sees only its own task;
these signatures are fixed, the bodies are theirs. A dataclass is `frozen=True`, and every field
that can hold a title, a file name or a text is `field(repr=False)`.

| Produced by | Name and signature | Consumed by |
|---|---|---|
| 1 | `document_jobs.JobState` (`StrEnum`: `queued`, `reading`, `read`, `approved`, `stored`, `refused`, `cancelled`); `Lane` (`StrEnum`: `light`, `heavy`) | 2, 5, 7, 8, 10 |
| 1 | `document_jobs.DocumentJob` (`id`, `file_sha256`, `file_name`, `format`, `lane`, `suggested_level`, `state`, `units_total`, `units_done`, `unit_failures`, `refusal_reason`, `replaces_source_id`, `title`, `level`, `document_date`) | 2, 5, 7, 8 |
| 1 | `async insert_job(conn, job: NewJob) -> int`; `async claim_next(lanes: frozenset[Lane]) -> DocumentJob \| None`; `async stage_unit(job_id: int, unit_index: int, text: str, ocr_confidence: float \| None) -> None` (an upsert on `(job_id, unit_index)`); `async advance(job_id: int, state: JobState, *, reason: str \| None = None) -> None`; `async approve(conn, job_id: int, approval: JobApproval) -> None`; `async staged_units(job_id: int) -> list[StagedUnit]`; `async finish(job_id: int, state: JobState) -> None` (deletes the units) | 2, 4, 5, 6, 7, 8 |
| 2 | `document_inbox.async intake_once(now: datetime) -> int \| None` (the new job's id); `document_gate.lane_of(...) -> Lane` | 5 |
| 3 | `server.idle_gate.IdleGate` with `request_started() -> None`, `request_finished() -> None`, `turn_ended(now: datetime) -> None`, `is_idle(now: datetime) -> bool`, `busy: asyncio.Event` (set while a request is in flight); one module instance `idle_gate` | 5, 6, `conversation_jobs` |
| 4 | `document_extract.async read_range(path: Path, rule: FormatRule, first: int, count: int, *, on_unit: Callable[[int, str, float \| None], Awaitable[None]], cancel: asyncio.Event) -> RangeOutcome` | 5, 10 |
| 5 | `document_queue.start_queue(transcribe: Transcribe) -> None`, `async stop_queue() -> None`, `async run_tick(now: datetime) -> None`; `type Transcribe = Callable[[bytes], Awaitable[str]]` (WAV, 16 kHz, mono, int16 in) | `main.py`, 6, 8 |
| 7 | `document_titles.title_from_file_name(name: str) -> TitleSuggestion` (`base: str`, `number: int \| None`); `fold_title(title: str) -> str`; `suggest_date(first_pages: list[str]) -> date \| None`; `async version_candidate(owner: int, base: str, text: str) -> int \| None` (a source id) | 7, 8, 11 |
| 8 | `document_originals.keep_original(path: Path, sha256: str) -> Path`; `original_path(sha256: str) -> Path \| None`; `delete_original(sha256: str) -> None` | 9, 10 |
| 10 | `document_reread.async plan_rereads() -> RereadPlan` (`reembed: list[int]`, `reread: list[int]`, `without_original: list[int]`) | 7 (`docs queue`), `conversation_jobs` |
| 11, 12, 13 | `DocumentCue` gains `named_number: int \| None = None`, `named_date: date \| None = None`, `listing: bool = False`, `followup: bool = False` | the controller |
| 13 | `document_followup.remember(person_id: int, source_id: int, now: datetime) -> None`; `source_for(person_id: int, now: datetime) -> int \| None`; `reset() -> None` | the controller, both voice routes |

---

## Permitted files

Paths under `server/src/server/` unless they start with `tests/`, `docs/`, `scripts/` or the root;
a need outside the list stops the plan for Pipec.

| Task | Files |
|---|---|
| 1 | `memory/migration_026_document_queue.sql` (new), `db.py` (the registry line), `memory/document_jobs.py` (new), `memory/document_store.py` (the date column), `docs/architecture/data-dictionary.md`; `tests/integration/test_document_jobs.py` (new), `tests/integration/test_documents_schema.py` |
| 2 | `memory/document_inbox.py` (new), `memory/document_gate.py` (the lane only), `settings.py`, `.env.example`; `tests/integration/test_document_inbox.py` (new), `tests/unit/test_document_gate.py` |
| 3 | `server/idle_gate.py` (new), `main.py` (the in-flight middleware and the lifespan), `memory/conversation_jobs.py`, `settings.py`, `.env.example`; `tests/unit/test_idle_gate.py` (new), `tests/integration/test_conversation_jobs.py`; `scripts/ollama_cancel_probe.py` (new, the D-29 measurement) |
| 4 | `memory/document_extract.py` (a range and an async runner), `memory/document_scanned.py` (`--first`, `--count`); `tests/integration/test_document_extract.py`, `tests/unit/test_document_scanned.py` |
| 5 | `memory/document_queue.py` (new), `main.py` (start and stop the worker), `settings.py`, `.env.example`; `tests/integration/test_document_queue.py` (new) |
| 6 | `memory/document_media.py` (windows instead of text), `memory/document_queue.py`, `main.py` (inject the server's transcriber); `tests/unit/test_document_media.py`, `tests/integration/test_document_queue.py` |
| 7 | `memory/admin_docs_queue.py` (new), `memory/document_titles.py` (new: title from the file name, folding, uniqueness, date suggestion), `memory/document_report.py` (the near-duplicate line), `admin_cli.py` (the four commands); `tests/unit/test_document_titles.py` (new), `tests/integration/test_admin_docs_queue.py` (new) |
| 8 | `memory/document_queue.py` (the store), `memory/document_originals.py` (new), `memory/admin_docs.py` (`add` keeps the original, uses `document_titles`); `tests/integration/test_document_originals.py` (new), `tests/integration/test_admin_docs.py` |
| 9 | `memory/admin_docs.py` (`replace`), `admin_cli.py`, `memory/deletion_register.py` (the original's deletion and its replay), `memory/data_export.py` (an assertion only, if needed); `tests/integration/test_admin_docs.py`, `tests/integration/test_deletion_register.py`, `tests/integration/test_data_export.py` |
| 10 | `memory/document_reread.py` (new), `memory/document_store.py` (re-embed after a contextualizer change), `memory/conversation_jobs.py` (the re-embed piece), `memory/document_inbox.py` (the re-read match); `tests/integration/test_document_reread.py` (new) |
| 11 | `cognition/document_cues.py` (a number or a date in the named words), `memory/document_search.py`, `memory/document_answer.py`, `cognition/response_plan.py` (the closed phrases); `tests/unit/test_document_cues.py`, `tests/unit/test_document_answer.py`, `tests/integration/test_document_search.py` |
| 12 | `cognition/document_cues.py` (the listing cue), `memory/document_access.py` (the listing read), `cognition/response_plan.py`, `cognition/controller.py`; `tests/unit/test_document_cues.py`, `tests/unit/test_controller_documents.py` |
| 13 | `memory/document_followup.py` (new, the slot), `cognition/document_cues.py` (the follow-up forms and the held-title cue), `memory/document_access.py`, `cognition/controller.py`, `routers/transcribe.py`, `streaming.py` (the slot's wiring only); `tests/unit/test_document_followup.py` (new), `tests/unit/test_document_cues.py`, `tests/unit/test_controller_documents.py` |
| 14 | `docs/evals/0093-document-queue-measurements.md` (new) |
| 15 | `docs/runbooks/operator-manual.md`, `docs/architecture/current-state.md`, the Archify diagrams if they show documents (validate then deliver), `docs/evals/0093-document-queue-acceptance.md` (new), ADR 0043 (decisions 8 and 9 accepted, deviations), ADR 0042 (an *Amended by ADR 0043* note on decision 5), ADR 0034 (decision 1), the roadmap (row 9d), the plan board, `docs/plans/open/README.md`, `docs/plans/completed/README.md`, Pipec's local `docs/roadmap/tabla-tareas.md` |

**Rollback boundary.** Before the merge, the branch. After it, the code reverts cleanly with
`DOCUMENT_QUEUE_ENABLED=false`; migration 026 only adds tables and one column, so a revert leaves
them unused (no down path, as in migrations 024 and 025). Kept originals stay on disk until their
source is deleted.

---

## Task 0: Re-audit and baseline

- [ ] `git switch main && git pull`; create `feat/0093-document-loading-queue`.
- [ ] Verify items 1 to 8 of *What the code does today* on `main` (item 6 with a unit probe of
  each quoted question). **Stop and report** if one is false.
- [ ] Baseline: the CI selection, `pyright`, `mypy`, `ruff`; record the counts in Task 1's commit.

## Task 1: Migration 026, jobs, units and the document date (ADR 0043 decisions 8 and 9)

- [ ] **RED (schema guards):** `document_jobs` (`id`, `file_sha256`, `file_name` (the original
  name, for the title suggestion only), `format`, `lane` (`light`, `heavy`), `suggested_level`,
  `state` (`queued`, `reading`, `read`, `approved`, `stored`, `refused`, `cancelled`), `units_total`,
  `units_done`, `unit_failures`, closed `refusal_reason`, `replaces_source_id` (NULL, or the source
  a re-read or an approved new version replaces),
  the approval's `title`, `level` and `document_date`, times); `file_sha256` unique among live jobs
  (a partial unique index on the non-final states); `document_job_units` (`job_id`, `unit_index`,
  `text`, `ocr_confidence`, `UNIQUE (job_id, unit_index)`, `ON DELETE CASCADE`);
  `document_sources.document_date` (`TEXT`, an ISO date or NULL, `ADD COLUMN`); existing rows
  survive; the job's title is never in a log or a `repr`.
- [ ] **GREEN:** the migration (registered in `db.py`), `memory/document_jobs.py` (insert, claim,
  stage a unit as an upsert, advance, finish, list; every function names its state change), the
  data dictionary.

## Task 2: The folders and the intake (D-3, D-21, D-24)

- [ ] **RED:** a file still growing between two polls is not taken; `~$x.docx` and `.x` are
  ignored; a stable file is renamed into `queue/<job_id>/` and a `queued` job holds its hash, its
  name, its suggested level by folder and its lane; a hash equal to a stored source of the current
  `pipeline_version` refuses the job as a duplicate; equal to a source of another version makes a
  re-read job (`replaces_source_id`); equal to a live job refuses it; a file the gate refuses
  refuses the job with its closed reason and deletes the file (D-22); a symbolic link or a folder
  in the inbox is ignored; one file per tick; nothing happens when the gate of Task 3 says busy.
- [ ] **GREEN:** `memory/document_inbox.py`; `document_gate` returns the lane; `DOCUMENTS_DIR`,
  `DOCUMENT_QUEUE_POLL_S` in `settings.py` and `.env.example`; the folders created at start when
  the queue is on.

## Task 3: One idle gate for every background piece (D-29, the 143 s turn)

- [ ] **RED:** a middleware counts requests in flight; the gate says idle only with none in flight,
  no open conversation record and `DOCUMENT_QUEUE_QUIET_S` since the last turn **or since
  start-up**; `conversation_jobs.run_once` asks the gate before its first model call, so at
  start-up the diary waits the quiet period; a turn during a tick stops the tick before its next
  piece.
- [ ] **Measure (D-29):** `scripts/ollama_cancel_probe.py` starts a long background generation,
  closes the client after 2 s and records whether Ollama's next request is served at once (counts
  and times only, in Task 14's record). **Only if it is**, the gate cancels an in-flight background
  call when a request starts (one more RED test); otherwise the record says so and the quiet period
  alone stays.
- [ ] **GREEN:** `server/idle_gate.py`, the middleware in `main.py`, `conversation_jobs` on the
  gate; `DOCUMENT_QUEUE_QUIET_S` (120) in `settings.py` and `.env.example`.

## Task 4: The child reads a range, off the event loop (M10, ADR 0043 decision 8)

- [ ] **RED:** the child called with `--first k --count n` emits exactly pages *k* to *k+n-1*
  with the same token, progress and refusal lines as today; inside the server the child runs
  through `asyncio.create_subprocess_exec` and a concurrent request is served while it reads; the
  child runs below normal priority; a unit that fails three times refuses the job
  (`unreadable_page`); the structural checks re-run at each batch; the projected section count
  after a batch above the cap refuses the job early (D-4); `iroko-admin docs add` keeps its
  synchronous whole-file call and its behaviour.
- [ ] **GREEN:** the range in `document_scanned.py` and the extractor's child command, the async
  runner in `document_extract.py`; the per-page deadline and the memory cap of Plan 0092 unchanged.

## Task 5: The worker: two lanes, the window, batches and preemption (D-8, D-10)

- [ ] **RED (with a fake child and a fake clock):** a light job reads whenever the gate is idle; a
  heavy job only inside `DOCUMENT_QUEUE_WINDOW` and idle, or at once after `docs queue --now <job>`;
  one job and one batch at a time, `DOCUMENT_QUEUE_PAUSE_S` between batches, the gate re-checked
  before each; a batch starts only above `DOCUMENT_QUEUE_MIN_FREE_MB`; a request arriving mid-batch
  kills the child and the unfinished units are read again later; a job killed at unit *k* and
  resumed after a restart gives the same units as an uninterrupted one; a batch run twice leaves no
  duplicate unit; every step logs `event=document.job` with closed fields only.
- [ ] **GREEN:** `memory/document_queue.py` behind `DOCUMENT_QUEUE_ENABLED` (default `false`),
  started and stopped by the lifespan beside the conversation job; `DOCUMENT_QUEUE_WINDOW`,
  `DOCUMENT_QUEUE_BATCH_PAGES` (10), `DOCUMENT_QUEUE_BATCH_MINUTES` (5), `DOCUMENT_QUEUE_PAUSE_S`
  (5), `DOCUMENT_QUEUE_MIN_FREE_MB` in `settings.py` and `.env.example`, each marked as a starting
  value to measure.

## Task 6: Audio and video through the server's Whisper (D-2)

- [ ] **RED:** for a queued media job the child decodes the container (the allowlisted demuxer of
  Plan 0092) and emits windows of WAV, 16 kHz, mono, int16, one per minute; the worker hands each
  window to the transcriber the lifespan injects (the server's own Whisper, through its bounded
  executor) only while idle; a turn during a window drops that window and it is transcribed again
  later; the staged text equals `docs add`'s transcript of the same canary voice note; no window is
  kept after its unit is staged.
- [ ] **GREEN:** the windows in `document_media.py`; the media lane in the worker; `main.py`
  injects the transcriber (the queue does not import the speech module: dependency inversion,
  ADR 0031 decision 11).

## Task 7: The review under the PIN, with the server up (D-1, D-3, D-5, D-22, D-23, D-25, D-30, D-32, D-33)

- [ ] **RED:** `docs queue` (read-only) lists every live job with its state, units, elapsed time
  and an estimate, never a title before review; `docs pending` lists the read jobs (counts only);
  `docs review <job>` asks the PIN, shows the ingestion report (Plan 0092's counts) and the preview,
  a **near-duplicate** line when the job's normalised text is close to a stored source (counts and
  the source id only; a starting threshold, measured on the canaries), then asks: the **title**,
  suggested from the file name by `document_titles` (separators as spaces, a trailing number kept,
  the extension dropped, the copy marks of D-33 read as the base plus a number), refused when it
  folds equal to a stored or approved title of the owner, in which case the suggestion adds the
  document date (D-25); the **level**, suggested by the folder; the **document date**, suggested
  by D-30's patterns on the first two pages; and `SI`. It writes the approval and one audit row in
  one short transaction while the server runs. A **version candidate** (D-33: a base equal to a
  stored title, or a near-duplicate text) asks «¿Es una versión nueva de [id] {título}?
  (reemplazar / guardar aparte)»; *reemplazar* records the source to replace in the approval.
  `docs review --all` (D-32) shows one table of every read job and approves them with one PIN and
  one `SI`, leaving out (and listing) every job with a collision, a version candidate, a
  near-duplicate or a refusal. `docs cancel <job>` cancels; a job older than
  `DOCUMENT_QUEUE_REVIEW_DAYS` (14) is cancelled by the worker; a re-read job is reviewed alone or
  with `docs review --rereads` (D-23). Canary names for the RED tests: «informe canario.pdf»,
  «informe canario (1).pdf», «informe canario - copia.pdf», «Copia de informe canario.pdf», with
  the same and with different content.
- [ ] **GREEN:** `memory/admin_docs_queue.py`, `memory/document_titles.py`, the near-duplicate
  line in `document_report.py`, the four commands in `admin_cli.py`;
  `DOCUMENT_QUEUE_REVIEW_DAYS` in `settings.py` and `.env.example`.

## Task 8: The store in the server, and the original kept (D-1, D-6, D-12)

- [ ] **RED:** an approved job is stored by the server at its next idle tick with today's
  `insert_source` path (sections cut from the staged units, the dropped-section rule, the
  `pipeline_version`, the document date) and one audit row; the file moves to
  `originals/<sha256>`; the job's units, its folder and its staged text are gone (ADR 0038's
  byte-level test over the database file and its WAL); a crash between the store and the move is
  repaired at start-up (the source exists: move the file, finish the job); `docs add` (server
  stopped) also keeps the original; the original is opened only by the child; an approved job
  with `replaces_source_id` (a re-read or a new version, D-33) stores the new source and deletes
  the old one and its original through the deletion register, in that order, so a crash between
  them leaves the new one answering and the old one deleted at the register's replay.
- [ ] **GREEN:** the store in `document_queue.py`, `memory/document_originals.py`, `add` in
  `admin_docs.py` on the same titles module.

## Task 9: `docs replace` and the original's deletion (D-14, D-12)

- [ ] **RED:** `iroko-admin docs replace <id> <file>` (server stopped, PIN) reads the new file,
  keeps the title and the level, asks the date, stores the new source and deletes the old one
  through the deletion register; only the new text answers, the old is gone from FTS5, `vec0` and
  the WAL; deleting a source (remove, replace, forget) deletes its original, and the register's
  replay deletes an original a crash left behind; the export never holds an original (D-31).
- [ ] **GREEN:** `replace` in `admin_docs.py` and `admin_cli.py`; the original in the register.

## Task 10: Reading again when the reader changes (ADR 0043 decision 9, Plan 0092's cut step 4)

- [ ] **RED:** when only the contextualizer or the embedding model changed, the sections of the
  listed sources are re-embedded in place by the background job (no original needed; deviation 2
  of ADR 0043); when the extractor or the chunker changed, a source **with** an original gets a
  heavy-lane re-read job from it; a source **without** one is listed in `docs queue` as «sin
  original: vuelve a dejar el archivo», and the same file dropped in the inbox becomes its re-read
  (D-24); an approved re-read replaces the old sections through the register and keeps the title,
  the level and the date; a re-read run twice changes nothing the second time; a `legacy` source
  re-read gets its pages.
- [ ] **GREEN:** `memory/document_reread.py`, the re-embed piece, the inbox's re-read match.

## Task 11: Alike titles and the date in the answer (D-25, D-14)

- [ ] **RED (canaries «informe canario 1», «informe canario 2», «informe canario 3»):** «¿qué
  dice el informe canario 2 sobre …?» reads only the second; «¿qué dice el informe canario del 3
  de marzo sobre …?» reads the one of that date; «¿qué dice el informe canario sobre …?» answers
  from the best section among the three and says «Tengo tres con ese nombre; según informe canario
  2, del …, página N: …»; a source with a date is quoted «según {título}, del {fecha}, página N:»,
  one without a date as today; the three answer invariants of Plan 0092 still hold.
- [ ] **GREEN:** the number or date in the cue's named words, the search's alike-title rule, the
  closed phrases.

## Task 12: «¿Qué documentos tienes?» (D-26)

- [ ] **RED:** «¿qué documentos tienes?», «¿qué documentos tengo?», «¿qué papeles míos tienes?»
  are the closed listing cue; the face-identified owner alone hears the count and up to five titles,
  most recent first, and «y N más; pregúntame por un nombre o un tema»; with a second face the
  `sensitive` titles are left out of the count and the list; nobody identified hears the generic
  denial; the audit row comes before the read; the log has counts only; no model is called.
- [ ] **GREEN:** the cue, the read in `document_access.py`, the template in `response_plan.py`,
  the controller branch.

## Task 13: The follow-up and the held title (D-27, D-28)

- [ ] **RED:** after a document answer, «¿y qué dice el informe sobre la dosis?» by the same
  identified person within the slot reads the same document; by another person, after
  `WORKING_MEMORY_IDLE_SECONDS`, after a restart or from an unknown speaker it is no cue (today's
  path); the slot holds a source id, never a text; «¿qué dice la epicrisis canaria?» with no cue,
  when «epicrisis canaria» is a held title, answers from it or «No lo encuentro en tus documentos»
  and never reaches the model; an ordinary sentence that mentions a held title's word without the
  question form still converses; `sensitive` documents follow the access rule on both paths.
- [ ] **GREEN:** `memory/document_followup.py`, the forms and the held-title cue, the wiring in
  both voice routes.

## Task 14: Measurements, verification and review

- [ ] Measure on the laptop with canaries (Pipec not rehearsing), counts and times only, in
  `docs/evals/0093-document-queue-measurements.md`: turn latency p95 with the queue idle and with a
  light and a heavy batch running (bound: the baseline plus the preemption time); the child's
  time to die after a turn starts; free memory at the start of a batch; the first-turn time after a
  start with a diary backlog, before and after Task 3; the D-29 probe; the near-duplicate threshold.
  Starting values of D-8 kept or changed only from these numbers.
- [ ] The CI selection, `just gate` (not while Pipec rehearses), the slow tests, `pyright`, `mypy`,
  `ruff`, the reserved-terms guard, `just audit`.
- [ ] Reviews (read-only, with probes): `security-auditor` (`opus`, medium) on Tasks 2, 7, 8 and
  13 (a planted inbox file, staged text at rest, originals, the access rule on the new paths);
  `database-architect` (`opus`, medium) on Tasks 1, 8, 9 (migration, two processes under WAL,
  byte-level deletion); `architect-reviewer` (`opus`, medium) on Tasks 3, 5, 6 (the single writer,
  the gate, the injected transcriber); the final review (`opus`, high) over the five review-focus
  points. Fixes with `superpowers:receiving-code-review`.

## Task 15: Hardware acceptance, and close

Pipec at the laptop, one step per message; Claude runs the backup and reads the logs; his files
stay out of the repository; the record holds outcomes only.

- [x] **1.** A proven backup of the real database; the server started with
  `DOCUMENT_QUEUE_ENABLED=true` (migration 026 applied). *Done, after a fix:* the real database had
  already run 026, so the column added to it afterwards went to migration 027 (finding F-0).
- [x] **2.** While Pipec talks to the robot, a short typed PDF of his dropped in `inbox/normal/`: read
  between turns, no turn slower than the measured bound; `docs pending`, `docs review` (title
  from the file name, the date suggested), stored; asked by voice: quoted with its date and page.
  *Passed;* the text had no date to suggest, so the answer quotes title and page.
- [x] **3.** A long scan dropped in `inbox/sensitive/`: part read with `--now` during the day, a
  server restart midway (resumes at the first missing page), the rest in the night window; reviewed
  the next morning; stored; asked by voice. *Changed with Pipec's agreement:* an 87-page manual
  (light lane, then heavy, read in about 6 minutes with `--now`, stored) and a 10-page PDF with a bad
  text layer; **the restart midway was not done** (the read finished first; covered by the tests).
- [x] **4.** A voice note dropped in `inbox/normal/`: transcribed at night by the server's Whisper;
  stored. *Passed as a re-read of a stored voice note, transcribed with `--now` in 22 s and approved
  with `--rereads`.*
- [ ] **5.** The documents stored before Plan 0092 that Pipec still has, dropped again: recognised as
  re-reads, reviewed with `--rereads`, stored with pages; one asked by voice names its page. *Not run:
  Pipec no longer has the originals (the re-read path was proven in step 4).*
- [ ] **6.** Three documents with alike titles: one picked by its number, one by its date, one by
  neither (the answer says which); «¿qué documentos tienes?» alone and with a second face; a
  follow-up that names no document; a held title asked with no cue. *Not run (Pipec's cut); covered by
  the tests.*
- [ ] **7.** The first turn after a start with the diary's backlog: its time against the 143 s of
  the 0092 sitting. *Not run live; measured offline: 15.5 s against 83.1 s without the gate
  ([measurements](../../evals/0093-document-queue-measurements.md), section 9).*
- [ ] **8.** A batch: several files of Pipec's fixed trial folder dropped at once, among them a copy
  with «(1)» and the same content (refused as a duplicate) and a «- copia» with a different content
  (asked as a version: once *reemplazar*, once *guardar aparte*); `docs review --all` approves the
  rest with one `SI`. *Not run (Pipec's cut); covered by the tests.*

Record in `docs/evals/0093-document-queue-acceptance.md` (**done**); ADR 0043 decisions 8 and 9
accepted with deviations (**done**); the documents of Task 15's row updated (**done**, except the
operator manual, which the follow-ups of the record list; the Archify diagram is regenerated apart); the plan to
`completed/` (**done**).

## Completion criteria

1. Restart, idempotency, preemption and byte-level deletion tests pass (W4's four regression
   tests of the draft); a long canary scan and a canary recording load while the server answers
   turns, with one restart midway, and turn latency p95 stays within the measured bound.
2. Nothing is stored without an approval under the PIN; the CLI writes only approvals and cancels
   while the server runs.
3. Every stored source keeps its original; deleting a source deletes it; the export holds none.
4. A `pipeline_version` change re-embeds or re-reads exactly the listed sources, idempotently; a
   pre-0092 document dropped again gets its pages.
5. Alike titles are told apart, the listing and the follow-up answer by template with no model,
   and a held title asked with no cue never reaches the model.
6. A batch is approved with one PIN and one `SI`, leaving out every doubtful job; a copy's marks
   are read as one base name, and a version is replaced or kept apart only by the owner's answer.
7. The CI selection, `just gate`, the slow tests, the type checkers, `ruff`, `just audit` and the
   reserved-terms guard pass; Task 15 passes on hardware.

## Non-goals

Loading by voice; the loopback upload page of ADR 0025 (a later door to the same inbox); `/health`
counts and a spoken notice about the queue (D-5, later); parallel readings or a second machine; an
OS cron; new formats; a model in the answer path; a guard on the model's free path for medical
claims with no document (row 9c or its own plan); retention and validity of a document (E7, its own
decision); originals in the export (D-31); subfolders in the inbox; a knowledge set per use case;
any change to the API, the robot or the camera reading.

## Not done here, with its owner

| Subject | Why not here | Owner |
|---|---|---|
| The model inventing facts about a named person on the free path (0092 step 3 (1)) | Not a document: the generic prompt's grounding, needs a measured guard | Row 9c or its own plan |
| A spoken notice «terminé de leer …» and `/health` counts | D-5 | After this plan |
| The web or loopback upload | ADR 0025, after the line | The remote half of ADR 0025 |
| Retention and validity (an expired prescription) | E7 | Its own decision (ADR 0043 *Not decided here*) |
| A knowledge set per use case (every file about one illness for a carer, every comic for a fan) | Not a personal document: what it is, who reads it in the family profile, and the laptop's scale (67 minutes for 750 scanned pages; search measured at tens of thousands of sections) | Its own ADR after this plan |
| A repeated header read by the OCR with small differences (0092 step 2) | A reading rule, measured on real scans | A later reading plan (R4, ADR 0043 decision 7) |
| `DOUBTFUL_OCR_BELOW` recalibration on real scans (733 of 749 pages doubtful) | A reading threshold, not the queue | The same later reading plan |
| A `sensitive` held title asked with no cue («¿qué dice la guía de cuidados del remedio?») still reaches the model: the text-only title hint compares only `normal` titles (commit aa2ee7ca), because it runs before anyone is identified and a match would be a timing signal to a stranger. A sensitive document is asked by its cue («mi guía …»). Pending fix: answer it without the model and without the timing signal (for example, judge the identity on every question while the owner holds a sensitive title, or make the work the same whether a title matches) | Pipec's ruling (2026-12-15): keep the timing protection now, the fix later; Task 15 step 6 uses a `normal` file | A later plan on the document voice paths |
| What the hardware sitting found and 0093 did not build: findings F-1 to F-18 (a link-bearing PDF refused, a bad text layer, vectors 5 sections per tick, the cue list, a voice note stored as one section, and others) | Outside the queue's goal, or a product decision | Each with its owner in the [acceptance record](../../evals/0093-document-queue-acceptance.md) |

## Self-review (2026-12-08)

- **Spec coverage:** ADR 0043 decision 8 → Tasks 1 to 8 (inbox 2, idle and lanes 3 and 5,
  resumable units 1 and 4, Whisper 6, review 7, store 8, staged-text deletion 8); decision 9 →
  Tasks 8 (originals), 9 (replace), 7 and 11 (date), 10 (re-read). Draft register: M10 → 4; P1 → 4,
  5; Q7 → 7, 9, 11; Q9 near-duplicates → 7; H10 → 5 (memory floor); Plan 0092 deviation 2 →
  10. Plan 0092 hand-offs (draft section 11): 1 → 10; 2 → 7, 11; 3 → 12; 4 → 13; 5 → 13 in part,
  the rest out with its owner; 6 → 3; 7 → *The flow* and 2. Pipec's additions: D-32 (batch) → 7;
  D-33 (copies and versions) → 7, 8; the two folders → 2 (a subfolder is ignored).
- **Interfaces:** `document_jobs` (Task 1) feeds the inbox (2), the worker (5, 6), the review (7)
  and the store (8); the gate (3) is the worker's and the conversation job's one idle rule;
  `document_titles` (7) serves the review and `docs add` (8); `document_originals` (8) serves the
  re-read (10) and the register (9); the follow-up slot (13) holds a source id only.
- **Placeholders:** none; the starting numbers (quiet, pause, batch, free-memory floor,
  near-duplicate threshold) are measured in Task 14 before they are fixed.
