# 0095 — Small fixes of the 0093 sitting: noise that is no turn, a check before the PIN, readable logs

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (one implementer, one
> review at the end). Steps use checkbox (`- [ ]`) syntax for tracking.

> **Status:** **Implemented** 2026-12-23 (approved by Pipec the same day, with its merge once
> everything is green), on `fix/0095-small-fixes`, one PR. Its hardware check waits for the last
> sitting. One addition from the final review: the log file's formatter writes an extra called `level`
> as `extra_level`, so it never hides the severity (`server/src/server/logging_setup.py`).
>
> **Source (the spec):** findings F-2, F-3, F-10, F-13 and F-16 of
> [Plan 0093's hardware record](../../evals/0093-document-queue-acceptance.md). No new audit.

**Goal:** House noise neither reaches the model nor stops the document queue; a missing job number is
said before the PIN; the console says which job is read and stops printing one line per embedding.

**Architecture:** Each fix goes where its cause lives: the transcript filters of `stt.py`, the idle
gate's middleware, the queue CLI's entry point, the queue's log line, the logging configuration. No
new module, setting, dependency, migration, wire or robot change.

**Tech Stack:** Python 3.12, FastAPI, pytest (markers `unit` / `integration`), `just`.

## Executive summary (for Pipec)

- **Problem.** A clip of pure noise became 223 «¡» and went to the model. Every noise counts as
  activity, so the queue does not read documents until the robot is switched off. `docs review` with
  no number asks for the PIN and only then complains. The console does not say which job it reads,
  and prints hundreds of `httpx` lines.
- **Solution, by steps.** (1) A transcript with no letter and no digit is silence, in a turn and in
  a voice note. (2) A turn that
  heard nothing, or nothing clear, no longer restarts the two quiet minutes. (3) The missing number
  is said before the PIN. (4) The job's line says number, format, lane, level and units, never a
  title. (5) `httpx` only speaks on a warning.
- **Left out, with their reason.** F-1, a text layer with swapped letters: it needs samples to
  measure a rule that refuses no good PDF. F-4, document names as hints to the speech-to-text: an
  idea, to measure. F-6, the memory floor, and F-15, the pause that cuts a question: both are values
  to choose on hardware, in the last sitting. F-14, count questions: measured again there, now that
  the vectors arrive at once. The sensitive held title asked with no cue: row 9c, with the other
  ways of reaching a document.

## Required reading

- The 0093 record's *Findings of the sitting* (F-2, F-3, F-10, F-13, F-16) and its *Owners* list.
- [ADR 0043](../../adr/0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
  decision 8 (background reads only when idle).
- The docstrings of `server/src/server/idle_gate.py` and `server/src/server/stt.py`
  (`_transcribe_sync`, `recording_window_text`).

## What the code does today (verified 2026-12-23 on `main` at `dac15c29`)

- Both voice routes leave through the same two exits before `_turn_recorder` is built: an empty
  transcript raises 422, an unclear one speaks a fixed phrase. Neither opens a conversation record,
  so the record does not hold the queue after them.
- Neither route receives the ASGI request: `heard_nothing` needs a `request: Request` parameter,
  which FastAPI injects and the wire does not show.
- `InFlightMiddleware` calls `turn_ended` in a `finally` for every counted request.
- `_with_pin` writes `_NEEDS_JOB` after `verify_pin`; one test already reads that phrase.
- `_log_step` receives steps with a job, with only a job id (`folder_left`, `cleaned`) and with
  neither (`memory_low`). A job's `level` is `None` until the owner's review.
- The server calls Ollama with `httpx`, whose logger is `httpx`; `httpx2` has its own logger and is
  not imported by the server. The JSON log writes every extra field, with no list to extend.

## Global Constraints

- No new dependency, setting, migration (schema stays 27) or robot change.
- No real household data in tests or docs: invented titles and file names only.
- No `print`, f-strings in log calls, bare `except` or `os.path`; Google docstrings; type hints.
- Each task: the red test observed, then code, then its focused tests green, then one commit with
  `git add` of explicit paths.
- Never `uv sync` without `--extra cuda`. The gate never runs while Pipec runs models.

- `POST /transcribe`, the stream events and every spoken text stay as they are.
- No log line holds a title, a file name, a path or a read text; the level is the closed word
  `normal` or `sensitive`.
- Commits: Conventional Commits, at most 72 characters, scope of the change, `(0095)`.

## Review Focus

1. A short real answer («sí», «5») is still a turn: it reaches the controller and restarts the quiet
   period. → Tasks 1 and 2.
2. A turn that fails with an error restarts the quiet period, as today. → Task 2.
3. Two requests at once, one of noise and one a real turn: the real one restarts it. → Task 2.
4. `docs review --all` and `--rereads` have no number and still ask for the PIN. → Task 3.
5. An `httpx` warning still reaches the console and the file. → Task 5.
6. A person who was not understood repeats at once, while the queue has just started: the new request
   interrupts the reading, as today, and the read units are kept. → Task 2.

## Files (the permitted scope)

| Task | Production | Tests |
|---|---|---|
| 1 | `server/src/server/stt.py` | `tests/unit/test_stt_echo_guard.py`, `tests/unit/test_stt_recording_window.py` |
| 2 | `server/src/server/idle_gate.py`, `server/src/server/routers/transcribe.py` | `tests/unit/test_idle_gate.py`, `tests/integration/test_document_queue.py` |
| 3 | `server/src/server/memory/admin_docs_queue.py` | `tests/integration/test_admin_docs_queue.py` |
| 4 | `server/src/server/memory/document_queue.py` | `tests/integration/test_document_queue.py` |
| 5 | `server/src/server/logging_setup.py` | `tests/unit/test_aiosqlite_logging.py` |
| 6 | `docs/architecture/current-state.md`, `docs/plans/README.md`, `docs/evals/0093-document-queue-acceptance.md`, this plan | — |

## Non-goals

No rule for repeated words («ja ja ja») or for low murmurs: only a transcript with no word at all.
No change to the quiet period, the memory floor, the speech detector or the pause that ends a
question. No other 0093 finding.

---

### Task 0: Branch and baseline

- [x] **Step 1:** `git switch -c fix/0095-small-fixes` from an up-to-date `main`; move this plan to
  `docs/plans/open/` and commit it `docs: plan 0095, small fixes of the 0093 sitting (0095)`.
- [x] **Step 2:** Run the test files of the table above with `uv run --no-sync pytest <files> -q` and
  save the result in `.superpowers/sdd/0095-small-fixes/baseline.txt`. Expected: all pass; a failure
  is recorded before any change.

### Task 1: Noise is silence (F-13)

**Files:** Modify `server/src/server/stt.py`; Test `tests/unit/test_stt_echo_guard.py`

**Interfaces:** Produces `is_wordless(transcript: str) -> bool` in `server.stt`: `True` when the text
holds no letter and no digit.

- [x] **Step 1: Failing tests.** `is_wordless` is `True` for `"¡" * 223`, `"... ?"` and `"♪♪"`, and
  `False` for `"sí"`, `"5"`, `"¡Ay!"` and `""` (an empty transcript has its own path).
  `_transcribe_sync` with a transcript of `"¡" * 223` returns `""`, also when its confidence is under
  `whisper_unclear_logprob`. `recording_window_text` returns `""` for the same transcript and leaves
  `"5"` as it is.
- [x] **Step 2: Run** `uv run --no-sync pytest tests/unit/test_stt_echo_guard.py
  tests/unit/test_stt_recording_window.py -q`. Expected: the new tests FAIL.
- [x] **Step 3: Implement** it with `_normalize_words`, checked in `_transcribe_sync` before the
  confidence check and in `recording_window_text`, with a warning that holds the length and not the
  text.
- [x] **Step 4: Run** both files again, then the other `tests/unit/test_stt_*.py`. Expected: PASS.
- [x] **Step 5: Commit** `fix(stt): a transcript with no words is silence (0095)`.

### Task 2: A turn that heard nothing is not activity (F-16)

**Files:** Modify `server/src/server/idle_gate.py`, `server/src/server/routers/transcribe.py`; Test
`tests/unit/test_idle_gate.py`, `tests/integration/test_document_queue.py`

**Interfaces:** Produces `heard_nothing(scope: Scope) -> None` in `server.idle_gate`: marks the request,
and the middleware then skips `turn_ended`. The mark lives in `scope["state"]`, which the middleware
creates when it is missing. In flight, the request counts as today.

- [x] **Step 1: Failing tests.** Through the middleware with a fake clock: a marked request leaves the
  quiet period where it was; an unmarked one, and one that raises, restart it; a marked and an
  unmarked one at the same time restart it. Through the two voice routes, with a fake transcriber:
  an empty and an unclear transcript leave the gate idle afterwards and `has_open_record()` false;
  «sí» restarts the quiet period. A request that arrives while a job is read right after a marked
  one interrupts it, and `units_done` keeps what was read.
- [x] **Step 2: Run** both files. Expected: the new tests FAIL.
- [x] **Step 3: Implement.** Both voice routes gain `request: Request` and call
  `heard_nothing(request.scope)` at their two early exits, before the 422 is raised and before the
  fixed phrase is answered. The middleware reads the mark in its `finally`.
- [x] **Step 4: Run** both files. Expected: PASS.
- [x] **Step 5: Commit** `fix(documents): house noise no longer stops the queue (0095)`.

### Task 3: The number before the PIN (F-2)

**Files:** Modify `server/src/server/memory/admin_docs_queue.py`; Test
`tests/integration/test_admin_docs_queue.py`

- [x] **Step 1: Failing test.** `docs review` with no number, `--all` or `--rereads` writes
  `_NEEDS_JOB`, returns 1, never calls `verify_pin` and writes no audit row. With `--all`,
  `--rereads` or a number it does call it. A bad actor label is still refused first.
- [x] **Step 2: Run** the file. Expected: the first part FAILS.
- [x] **Step 3: Implement:** the check moves from `_with_pin` to `run_queue`, after the actor label
  and before `verify_pin`; it leaves `_with_pin`, so the phrase is written in one place.
- [x] **Step 4: Run** the file. Expected: PASS.
- [x] **Step 5: Commit** `fix(admin): review asks for the number before the PIN (0095)`.

### Task 4: The job's line says which job (F-3)

**Files:** Modify `server/src/server/memory/document_queue.py`; Test
`tests/integration/test_document_queue.py`

- [x] **Step 1: Failing test.** The message of a read step is
  `Document queue: read (job 7, pdf, light, normal, 10/87)`. The level is the job's own, or the
  suggested one while the owner has not reviewed it. With no units the last part is left out. A step
  with only a job id is `Document queue: cleaned (job 7)`; one with neither stays
  `Document queue: memory_low`. A job with an invented title and file name leaves neither in any
  record.
- [x] **Step 2: Run** the file. Expected: the first part FAILS.
- [x] **Step 3: Implement** it in `_log_step`; the structured fields stay and gain `format` and
  `level`.
- [x] **Step 4: Run** the file. Expected: PASS.
- [x] **Step 5: Commit** `feat(documents): the queue's log line names its job (0095)`.

### Task 5: `httpx` speaks on a warning (F-10)

**Files:** Modify `server/src/server/logging_setup.py`; Test `tests/unit/test_aiosqlite_logging.py`

- [x] **Step 1: Failing test.** After `configure_logging`, the logger `httpx` drops INFO and keeps
  WARNING, with `LOG_LEVEL` at INFO and at DEBUG.
- [x] **Step 2: Run** the file. Expected: FAIL.
- [x] **Step 3: Implement** the entry beside `aiosqlite`.
- [x] **Step 4: Run** the file. Expected: PASS.
- [x] **Step 5: Commit** `chore(logging): httpx speaks only on a warning (0095)`.

### Task 6: Gate and close

- [x] **Step 1:** One review of the whole branch; fix what is Critical or Important.
- [x] **Step 2:** `just gate`, alone. Expected: green. (One failure, a second closed list of log
  fields in a test; fixed, and the whole set was green in the CI of PR #341.)
- [x] **Step 3:** Update `current-state.md` (F-16 leaves the queue's known limits), the 0093 record's
  owners, the board and this plan's status in the same PR. Push, PR, squash on green CI.
- [ ] **Step 4:** Its hardware check joins the last sitting: with the robot on and noise in the room, a
  file in the inbox is read.

## Rollback boundary

One squash commit with no migration, setting or stored value: reverting it restores today's behaviour.
Each task is also its own commit on the branch and none needs another.

## Exit criteria

1. A transcript with no letter and no digit never reaches the controller nor becomes a section.
2. An empty or unclear turn does not restart the quiet period; any other turn does.
3. `docs review` with no number never asks for the PIN.
4. The console names the job by number, format, lane, level and units, with no title or file name.
5. `just gate` green; the hardware check is listed in the last sitting.
