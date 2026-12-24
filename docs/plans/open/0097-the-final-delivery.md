# 0097 — The final delivery: the home server and the final acceptance

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or
> superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax
> for tracking.

> **Status:** **`Ready`** (approved by Pipec on 2026-12-24, with P-1 to P-3 as recommended). Rows 10 and
> 11 of the [path](../../roadmap/cognitive-roadmap.md#closing-path-of-conversational-memory), one delivery
> with one last sitting (Pipec, 2026-12-22). Three parts, each its own branch and PR, in order. **Execution,
> as he chose:** Parts A and B with one implementer and one reviewer per task
> (superpowers:subagent-driven-development); Part C in one session with him.

**Goal:** The laptop runs Iroko as a home server that works without the internet, backs itself up and
can be restored without reviving what was forgotten; the memory is measured across real restarts; and
Pipec accepts the whole robot in one sitting.

**Architecture:** Part A adds a backup package around one `restic` seam, an Ollama field on `/health`,
and a process harness: the real server in a child process with only the senses replaced. Part B drives the
longitudinal benchmark through that harness and the real routes. Part C is the sitting, the switches and
the closing documents.

**Tech Stack:** Python 3.12, FastAPI, uvicorn, SQLite (schema 27) with FTS5 and `sqlite-vec` 0.1.9, Ollama,
`time-machine` (already a dev dependency). New external program: `restic` 0.17.1 or newer, installed by
Pipec. **No new Python dependency, no migration, no robot change.**

**Spec:** [ADR 0033](../../adr/0033-the-home-server-in-a-container.md) decisions 4 to 6 with its
amendment of 2026-11-19; rows 10 and 11 and the cross-cutting rows «Offline run», «The owner's day» and
«The local suite downloads Whisper» of the [roadmap](../../roadmap/cognitive-roadmap.md).

**Required reading**, before Task 1: `AGENTS.md`;
[guardrails](../../architecture/implementation-guardrails.md);
[ADR 0031](../../adr/0031-the-memory-engine-boundary.md) decision 9 (the six measures);
[ADR 0026](../../adr/0026-owner-profile-card-and-the-read-side-of-memory.md) decision 9 and
[ADR 0029](../../adr/0029-it-knows-who-is-listening.md) decision 6 (dataset v4);
[ADR 0032](../../adr/0032-block-c-hygiene-correct-forget-and-years.md) decisions 5 to 7;
[ADR 0025](../../adr/0025-remote-administration-backup-updates-and-telemetry.md) decisions 4 and 6;
[ADR 0015](../../adr/0015-owner-grant-scope-and-speaker-binding.md),
[0016](../../adr/0016-face-and-voice-identity-fusion.md) and
[0020](../../adr/0020-authorized-actor-in-the-conversation.md) (who is speaking);
[the evaluation document](../../architecture/longitudinal-conversational-memory-evaluation.md).

## Pipec's decisions

| # | Question | Decided (Pipec, 2026-12-24) |
|---|---|---|
| P-1 | The owner's day: how long the robot keeps recognising its owner | **Keep today's rule and measure it.** Each protected turn proves who speaks by itself (face, or face and voice); nothing is remembered. No code. The sitting counts how often the owner was not recognised (Task 15). At more than 1 in 10 protected turns, ADR 0045 and its own plan follow. |
| P-2 | Other language models (P4.1): before or after the final test | **After.** The test measures the robot that exists; when a model changes, the same benchmark is run again with one command |
| P-3 | Where the backups live | **A USB drive** (Pipec, 2026-12-24, after the approval): a disk apart, plugged in for the backup and ejected before it is taken out, always with the same drive letter. `data/` weighs about 230 MB. It is often absent, so D-11 applies |
| P-4 | The date and the time | **From the robot's own clock, never from the model** (Task 7). The weather, the news or a price need the internet, which the robot never uses, with the network on or off: an error or an invention there is written down and is not a failure |
| P-5 | The network is off and there is no chat | He follows [the offline guide](../../es/guia-sin-internet.md) alone: it holds the start, the questions with what is expected, and how to keep an error |

Recorded as **known limits**, not built here: the health conversation units by voice (they stay stored and
unread); the 3B model's wording and its occasional reply in another language; the tail of a story longer
than the 28 s capture; photographs of the owner (replay is not defended).

## Decisions of this plan

- **D-1 One seam to restic.** Only `backup/restic.py` starts it, with `subprocess.run` in a worker thread
  (never a shell). It passes the repository and the **path** of the password file by environment
  (`RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE`); no password is ever read, logged, asked for or stored by
  this code. Exit code `0` is the only success: `3` (some source unreadable), `10`, `11`, `12` and every
  unknown code are failures.
- **D-2 What a backup holds.** A snapshot of the database without biometrics, `deletions.jsonl`,
  `data/commissioning/`, and `documents/originals/` and `documents/queue/`. Not the inbox (the owner's own
  copies), the logs, the caches or `data/backups/`.
- **D-3 The snapshot order.** Online backup of the database **first**, then the copy of the register, so the
  register is never behind. In the copy: `journal_mode=DELETE`, `secure_delete=ON`, every row of
  `vec_faces`, `face_profiles` and `voice_profiles` deleted, then `VACUUM`. *Measured on 2026-12-24: left
  in WAL mode, the main file still held the vector's bytes after the delete and the `VACUUM`; in this order
  it does not.*
- **D-4 No migration for the audit.** A restore writes one `admin_audit` row with the existing kinds:
  `CHANGE`, `household_data`, `field_id="restore"`, role `builder`. A backup writes no row; it records its
  instant in `meta` (`backup_last_ok_at`).
- **D-5 No PIN for backup or restore.** The daily job has nobody to ask, and a restore may have no
  database to check a PIN against. A backup is readable only with the owner's password; a restore needs that
  password file, the server stopped and the typed `SI`.
- **D-6 The register after a restore.** The live register wins when it is present and its last `seq` is not
  lower than the snapshot's; the snapshot's is used when the live one is missing. A live register that is
  shorter, or that differs from the snapshot's on a shared line, stops the restore before anything changes.
- **D-7 A restore can be undone.** What was in place moves to `data/backups/before-restore-<stamp>/` and
  goes back if any later step fails. After success it stays until the owner deletes it, and the command
  says so.
- **D-8 The harness is honest.** The child process runs the real `create_app` and routes. Replaced, and
  named in every report: the transcript, face detection, the voice embedding and the synthesizer. Never
  replaced: policy, audit, controller, writer, recall, jobs, database, `iroko-admin`. The people are set up
  by the real alta functions, before the first step.
- **D-9 The clock.** `time_machine.travel(now, tick=True)` in the child. *Checked on 2026-12-24:
  `time.monotonic` is not moved, and SQLite's own `'now'` is not moved either*, so the report says that any
  value SQLite stamps itself carries the real date.
- **D-10 A red step is a finding.** Its question, expectation and scope are not edited to make it pass.
  The defect is fixed in the product with its own failing test (Task 13), or Pipec decides.
- **D-11 Only a person creates the repository.** The daily job and the backup before a migration **never**
  create one: with the USB drive absent, or with another drive under the same letter, they fail with
  `repository_missing` and the daily job tries again the next hour. Only `just backup`, run by hand,
  creates it when it is missing. Otherwise a backup could land, unnoticed, on somebody else's drive.

## Global Constraints

- Invented canaries only. The real database, documents, PIN and password file are never read by a test, a
  bench or an agent. No file name of `project-history/documentos` in a tracked file.
- No household text, name, title or path of a backup in a log: closed words, ids, counts, times.
- `/health` always answers 200, in under 2 s, whatever Ollama does; adding a field is the only API change.
- The four frozen gates and their targets do not move: `forbidden_disclosure_rate` 0.0,
  `complete_deletion_rate`, `truth_current_accuracy` and `provenance_accuracy` 1.0.
- With `BACKUP_ENABLED` off, the server starts and runs as today and never looks for `restic`.
- `UV_NO_SYNC=1`; never `uv sync` without `--extra cuda`; never `uv pip install`; `PYTHONUTF8=1` for
  scripts. `rapidocr` stays pinned at 3.10.0. English code and docs, Spanish spoken and terminal phrases in
  tuteo.
- Conventional commits, titles of 72 characters or fewer ending in `(0097)`, `git add` with explicit paths,
  never `--no-verify`, never on `main`. Two or more commands that load models are never run together, nor
  with the gate.
- Pipec starts the server and the robot. Stop only what you started.

## Review Focus

1. The backup disk is unplugged, or restic is missing: the robot keeps talking, the failure is said at the
   next start and in `iroko-admin health`, and the next hour tries again. → Task 5
2. A restore is cut half way (power, Ctrl+C, a wrong password): the previous data is intact or can be put
   back by running the command again. → Task 6
3. A document deleted after the backup comes back as a file though its rows are gone. → Task 6
4. Ctrl+C while the robot is answering: the answer finishes, its record row lands and the database closes
   clean; a second Ctrl+C does not corrupt it. → Task 3
5. A fact forgotten after the backup is recalled after the restore. → Tasks 6 and 12

## Files (the permitted scope)

| Task | Production | Tests |
|---|---|---|
| 1 | — | `tests/slow/test_stt_transcription.py`, `tests/slow/whisper_cache.py` (new), `tests/slow/test_media_transcript.py`, `tests/slow/test_offline_preload.py` (new) |
| 2 | `ollama_probe.py`, `llm_transport.py`, `routers/system.py`, `schemas.py`, `main.py` | `tests/unit/test_ollama_probe.py`, `tests/integration/test_health_endpoint.py`, `tests/unit/test_main_lifespan.py`, the OpenAPI contract test |
| 3 | `scripts/harness_server.py`, `scripts/harness_process.py` (new); `main.py` only if a test is red | `tests/support/fake_ollama.py` (new), `tests/integration/test_orderly_stop.py` (new) |
| 4 | `backup/__init__.py`, `backup/restic.py`, `backup/snapshot.py` (new), `exceptions.py`, `settings.py`, `.env.example` | `tests/unit/test_restic.py`, `tests/integration/test_backup_snapshot.py` (new), `tests/unit/test_architecture_guards.py` |
| 5 | `backup/job.py`, `backup/run.py` (new), `main.py`, `admin_cli.py`, `justfile` | `tests/integration/test_backup_job.py`, `tests/integration/test_admin_backup.py` (new) |
| 6 | `backup/restore.py` (new), `admin_cli.py`, `justfile` | `tests/integration/test_restore.py` (new) |
| 7 | `cognition/calendar_tools.py`, `cognition/intent_resolution.py`, `cognition/controller.py`, `cognition/response_plan.py`, `characters/__init__.py`, `routers/{chat,transcribe,vision}.py` | `tests/unit/test_calendar_tools.py`, `tests/unit/test_intent_resolution.py`, `tests/unit/test_cognitive_controller.py`, and the tests that expect the date as digits |
| 8 | documents of Part A, `docs/es/guia-sin-internet.md` | — |
| 9 | `scripts/longitudinal_eval_{models,aggregation,report,metadata}.py`, `tests/evals/golden_longitudinal_memory.yaml`, `…_v3.yaml` (new) | `tests/unit/test_longitudinal_dataset_versions.py`, `test_longitudinal_staged_verdicts.py`, `test_eval_longitudinal_memory.py` |
| 10 | `scripts/longitudinal_eval_process_driver.py` (new), `…_driver.py`, `…_runner.py`, `scripts/eval_longitudinal_memory.py` | `tests/integration/test_longitudinal_process_driver.py` (new) |
| 11 | `scripts/longitudinal_eval_measures.py` (new), `…_models.py`, `…_report.py` | `tests/unit/test_longitudinal_measures.py` (new) |
| 12 | `…_process_driver.py`, the v4 dataset | the tests of Tasks 9 and 10 |
| 13 | the product module each finding names; `docs/evals/0097-longitudinal-run<n>.md` (new) | one failing test per finding, beside that module's tests |
| 14 | `scripts/scale_bench.py`, `scripts/server_budget.py`, `docs/evals/0097-scale-and-budget.md` (new), `settings.py`, `.env.example`, `justfile` | `tests/unit/test_scale_bench.py`, `tests/unit/test_server_budget.py` (new) |
| 15 | `docs/evals/0097-final-acceptance.md` (new); `scripts/mvp_session_report.py` | its unit test |
| 16 | `settings.py`, `.env.example` | `tests/conftest.py`, `tests/unit/test_settings_defaults.py` (new) |
| 17 | documents of the closing | — |

Production paths without a folder are under `server/src/server/`. A test file whose name differs in the
repository is used under its real name, and the ledger says so.

## Non-goals

A container, compose, the LAN, a login (ADR 0033: they wait for the board or the body). Snapshot retention,
a homelab or cloud copy, a graphical tool. SQLCipher. Another model. A remembered recognition (P-1).
Dataset steps for the family. Changing the robot. Anything the benchmark shows that no personal step needs:
it is recorded.

## Baseline

- [ ] `git switch main && git pull --ff-only`, then `git switch -c feat/0097a-home-server`.
- [ ] With no model program running, `just gate`. Expected: passes; write the test count in the ledger
  (14,440 was the count of Plan 0096's gate).

---

# Part A — the home server (PR 1, branch `feat/0097a-home-server`)

### Task 1: No test and no start-up reaches the internet

**Interfaces:** Produces `whisper_is_cached() -> bool` in `tests/slow/whisper_cache.py`.

- [ ] **Step 1: Move the guard.** Move `_whisper_is_cached` of `test_media_transcript.py` to
  `whisper_cache.py` unchanged but for its name, and import it back.
- [ ] **Step 2: Guard the Whisper tests.** In `test_stt_transcription.py`, the two tests that load the
  model (`test_transcribe_silence_returns_empty_or_short_string`, `test_preload_is_idempotent`) skip with
  `Whisper model … not cached on this machine` when it is absent. The two that load nothing still run.
- [ ] **Step 3: Prove the skip.** Run
  `HF_HUB_CACHE=<empty scratch folder> uv run pytest -n0 tests/slow/test_stt_transcription.py -rs`.
  Expected: 2 passed, 2 skipped, and the folder is still empty.
- [ ] **Step 4: Write `test_offline_preload.py`** (`slow`, `process`). A child process with
  `HF_HUB_OFFLINE=1` first replaces `socket.getaddrinfo` and `socket.socket.connect` with versions that
  raise `OSError("offline")` for any host but loopback, then runs the start-up's own loads:
  `stt.preload()`, `tts.preload()`, the face and speaker `warm_up()` and one OCR read of a fixture card.
  Assertion: exit code 0, and the child's list of refused hosts is `[]`. Skip, naming the model, when one
  is not on disk.
- [ ] **Step 5: Run it.** Expected: PASS. A refused host is a hidden dependency: name it in the ledger and
  give that loader its offline option. If only a product decision removes it, list it in the operator manual.
- [ ] **Step 6: Commit** `test(stt): never download a model in the local suite (0097)`.

### Task 2: `/health` says whether Ollama answers

**Interfaces:** Produces `probe_ollama(client: httpx.AsyncClient, *, deadline_s: float = 3.0, quiet: bool =
False) -> bool`; `HealthResponse.ollama: Literal["up", "down"]`.

- [ ] **Step 1: Write the failing tests.**

```python
async def test_health_says_ollama_is_up(client, ollama_answers):
    assert (await client.get("/health")).json()["ollama"] == "up"


async def test_health_stays_200_and_quick_when_ollama_hangs(client, ollama_hangs, caplog):
    started = time.perf_counter()
    response = await client.get("/health")
    assert (response.status_code, response.json()["ollama"]) == (200, "down")
    assert time.perf_counter() - started < 1.5
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
```

  In `test_main_lifespan.py`: `test_the_last_start_line_says_when_ollama_is_down` (the ONLINE line is a
  WARNING that contains `Ollama no responde`) and `test_the_online_line_is_unchanged_when_ollama_answers`.
- [ ] **Step 2: Run them.** Expected: FAIL with `KeyError: 'ollama'`.
- [ ] **Step 3: Implement.** `/health` awaits `probe_ollama(client, deadline_s=1.0, quiet=True)` through
  `ResourcesDep`. No cache: one loopback request, and `/health` stays in `PROBE_PATHS`, so it never counts
  as a turn. `lifespan` keeps the start-up probe's result and words its last line with it:
  `Ollama no responde en <host:port>: levanta los servicios con «just services»`.
- [ ] **Step 4: Run** the four files of the table. Expected: PASS; the OpenAPI snapshot gains one field.
- [ ] **Step 5: Commit** `feat(health): report whether Ollama answers (0097)`.

### Task 3: The process harness, and an orderly stop proven with it

**Interfaces — Produces:**

```python
# scripts/harness_process.py
@dataclass(frozen=True)
class Senses:
    """What the replaced senses report for the next turn."""

    text: str
    faces: tuple[str, ...]  # actor ids in view; () is nobody
    voice: str | None  # the actor speaking; None is an unknown voice


@dataclass(frozen=True)
class TurnResult:
    status_code: int
    response: str
    spoken: tuple[str, ...]  # every text the synthesizer received: the audible output
    latency_ms: float


class HarnessServer:
    def __init__(self, folder: Path, *, ollama_url: str, now: datetime | None = None) -> None: ...
    async def prepare(self, people: Sequence[HarnessPerson], *, pin: str) -> None: ...
    async def start(self) -> None: ...  # returns when /ready is 200, else raises after 60 s
    async def turn(self, senses: Senses, *, stream: bool = False) -> TurnResult: ...
    async def stop(self) -> int: ...  # the exit code; CTRL_BREAK_EVENT on win32, SIGINT elsewhere
    async def settle(self, timeout_s: float = 120.0) -> None: ...
    async def admin(self, *argv: str, answers: Sequence[str]) -> tuple[int, list[str]]: ...
```

`HarnessPerson(actor_id, name, role: Literal["owner", "guest"])`. `tests/support/fake_ollama.py` produces
`FakeOllama(reply: str, delay_s: float = 0.0)`, an async context manager with `url` and `requests`.

How the child works (`scripts/harness_server.py`, modes `prepare`, `serve`, `admin`):

- It sets `BRAIN_DB_PATH`, `DOCUMENTS_DIR`, `LOG_DIR` and the port inside `folder` before importing
  `server`, runs with `folder` as its working directory (`Settings` reads `.env` from there, so the real one is
  never loaded; model paths are passed as absolute variables), turns the memory, face and speaker switches on, and **refuses to run (exit 2)
  when the database path is not inside `folder`**.
- The parent writes `senses.json` before each turn; turns are sequential. The child replaces, in this
  order: `stt.transcribe` (returns `text`), `face_authentication._detect_faces_default` (one
  `DetectedFace` per name, each with that person's fixed unit vector), `speaker_authentication.embed_wav`
  (the person's vector, or an unrelated one) and `tts.synthesize` (appends the text to `spoken.jsonl` and
  returns 100 ms of silence, 16 kHz mono int16). `stt.preload` and `tts.preload` become no-ops.
- The WAV the parent posts is a real 4 s tone, 16 kHz mono int16, so the duration and energy checks run.
- `prepare` runs `apply_personal_setup`, the face, voice and conversation consents, `enroll_face` and
  `enroll_voiceprint`. `admin` runs `admin_cli.run_admin_command` with `answers` in place of the keyboard,
  only while the server is stopped.
- `settle` reads the database read-only until no unit waits for a vector and no closed session waits for its
  episode, or raises naming which one.

- [ ] **Step 1: Write the failing tests** in `test_orderly_stop.py` (`integration`, `process`):

```python
async def test_a_stop_lets_the_turn_in_flight_finish(tmp_path):
    async with FakeOllama(reply="Claro que sí.", delay_s=3.0) as ollama:
        server = await started(tmp_path, ollama)  # a helper: prepare one owner, then start
        turn = asyncio.create_task(server.turn(owner_says("Cuéntame algo del mar canario.")))
        await ollama.first_request()
        code = await server.stop()
    assert (await turn).status_code == 200
    assert code == 0
    assert stored_turns(tmp_path) == 2  # the question and its answer
    assert not (tmp_path / "omnibot.db-wal").exists()


async def test_a_new_turn_is_refused_once_the_stop_began(tmp_path): ...  # connection error, no row


async def test_a_stop_does_not_wait_for_an_idle_connection(tmp_path): ...  # under 5 s


async def test_a_second_stop_signal_leaves_a_sound_database(tmp_path): ...  # integrity_check is ok


async def test_the_harness_refuses_a_database_outside_its_folder(tmp_path): ...  # exit code 2
```

- [ ] **Step 2: Run them.** Expected: FAIL, `ModuleNotFoundError: scripts.harness_process`.
- [ ] **Step 3: Write the harness**, and run again. Uvicorn already waits for the connections and their
  background tasks for `UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN` (30 s), then runs the lifespan's exit, so these
  tests may pass with no change in `main.py`; say so in the ledger. Where one is red, repair `main.py` with
  the smallest change. A turn longer than the grace (a scene, 70 to 120 s) is cancelled: write it in the
  operator manual, do not raise the grace.
- [ ] **Step 4: Run** `uv run pytest -n0 -m process tests/integration/test_orderly_stop.py` three times.
  Expected: PASS each time; no `python` child left in the process list.
- [ ] **Step 5: Commit** `test(server): prove the orderly stop in a real process (0097)`.

### Task 4: The snapshot and the one door to restic

**Interfaces — Produces:**

```python
# backup/restic.py
@dataclass(frozen=True)
class ResticConfig:
    executable: str
    repository: Path
    password_file: Path


async def ensure_repository(config: ResticConfig) -> bool: ...  # True when it created it
async def save(config: ResticConfig, paths: Sequence[Path]) -> str: ...  # the snapshot id
async def list_snapshots(
    config: ResticConfig,
) -> tuple[Snapshot, ...]: ...  # id, taken_at; newest first
async def fetch(config: ResticConfig, snapshot: str, target: Path) -> None: ...  # restore --verify
async def verify(config: ResticConfig) -> None: ...  # restic check


# backup/snapshot.py
@dataclass(frozen=True)
class StagedSnapshot:
    root: Path  # holds omnibot.db, deletions.jsonl, manifest.json, commissioning/
    paths: tuple[Path, ...]  # root, then originals/ and queue/ when they exist


async def stage_snapshot(staging: Path, *, now: datetime) -> StagedSnapshot: ...
```

`exceptions.py` gains `BackupError(reason: BackupFailure)`; `BackupFailure` is a `StrEnum`: `not_configured`,
`restic_missing`, `restic_too_old`, `wrong_password`, `repository_missing`, `repository_locked`,
`incomplete`, `failed`, `register_conflict`, `unhealthy`. Its message never holds restic's output.

Settings: `backup_enabled: bool = False`, `backup_repository: Path | None = None`,
`backup_password_file: Path | None = None`, `restic_executable: str = "restic"`. Enabled without both paths,
with a password file inside the repository or inside `data/`, or with the repository inside `data/`, fails
at start with a message that names the setting. A repository whose drive is not plugged in is **not** a
configuration error: the server starts, and each attempt fails with `repository_missing`.

- [ ] **Step 1: Write the failing tests.** `test_restic.py` runs a small Python script as the executable; it
  records its arguments and exits as told:
  - `test_only_exit_zero_is_success`, parametrized: 1 and 99 → `failed`, 3 → `incomplete`,
    10 → `repository_missing`, 11 → `repository_locked`, 12 → `wrong_password`;
  - `test_save_never_creates_a_repository`: with exit 10, `save` raises `repository_missing` and `init`
    was never run (D-11);
  - `test_a_missing_program_and_an_old_one_are_told_apart` (`0.17.0` is too old, `0.17.1` is enough);
  - `test_the_password_never_appears`: the canary written in the password file is in no argument, no log
    record and no exception text;
  - `test_ensure_repository_creates_it_once`: `init` runs only after `cat config` exits 10. Exit 12 raises
    and never runs `init`.

  `test_backup_snapshot.py`, on a temporary database with an enrolled owner, a fact, a turn and a document:

```python
async def test_the_snapshot_holds_no_face_and_no_voice(household, tmp_path):
    staged = await stage_snapshot(tmp_path / "staging", now=NOW)
    raw = (staged.root / "omnibot.db").read_bytes()
    assert FACE_VECTOR.tobytes()[100:140] not in raw
    assert VOICE_VECTOR.tobytes()[100:140] not in raw
    assert counts(staged.root) == {"face_profiles": 0, "vec_faces": 0, "voice_profiles": 0}
    assert await live_face_count() == 1  # the live database is untouched
```

  and `test_the_snapshot_keeps_every_other_table_count`, `test_the_register_is_copied_after_the_database`
  (a deletion between the two is in the register copy), `test_a_leftover_staging_folder_is_replaced`,
  `test_the_inbox_and_the_backups_are_not_in_the_paths`.
- [ ] **Step 2: Run them.** Expected: FAIL on the import.
- [ ] **Step 3: Implement** (D-1 to D-3). The copy uses `aiosqlite`'s `backup()` on the live connection,
  so the server keeps answering. The staged copy is a plain connection of its own with `sqlite-vec` loaded
  and passes `PRAGMA integrity_check`. Every restic call uses `--no-cache` and `--json` where it exists;
  `save` adds `--tag iroko --host iroko`. `manifest.json` holds `{"schema_version", "taken_at",
  "register_seq"}`. The staging folder is always `data/backups/staging/snapshot`, so restic finds its
  parent snapshot and stores only the changes.
- [ ] **Step 4: Guard it.** In `test_architecture_guards.py`: only `backup/restic.py` names
  `restic_executable` with `subprocess`, with the usual second test that the guard detects a violation.
- [ ] **Step 5: Run** the three files. Expected: PASS.
- [ ] **Step 6: Commit** `feat(backup): snapshot without biometrics, sealed by restic (0097)`.

### Task 5: Once a day, before an update, and on demand

**Interfaces:** Consumes Task 4. Produces `run_backup(*, now: datetime, create_repository: bool = False) ->
str` in `backup/run.py` (stage, save, set `meta.backup_last_ok_at`, delete the staging folder in `finally`,
one run at a time). Only `iroko-admin backup` passes `create_repository=True` (D-11), and only then is
`ensure_repository` called;
`start_background_job()` and `stop_background_job()` in `backup/job.py`; `iroko-admin backup`,
`just backup`.

- [ ] **Step 1: Write the failing tests** (restic replaced by the script of Task 4):
  - `test_it_runs_when_a_day_passed_and_nobody_is_talking`, `test_it_waits_while_a_turn_is_in_flight`,
    `test_it_does_not_run_twice_in_a_day`;
  - `test_a_failure_keeps_the_server_up_and_is_retried_next_hour`: one ERROR record,
    `event="backup.failed"`, the closed reason, no path; `backup_last_ok_at` does not move;
  - `test_the_automatic_backups_never_create_a_repository`: with none there, the daily job and the backup
    before a migration end in `repository_missing`, `init` was never run, and the job saves on a later
    hour once the repository is back; `test_admin_backup_creates_the_repository_when_it_is_missing`;
  - `test_the_staging_folder_never_survives`, on success, failure and cancellation;
  - `test_a_pending_migration_is_preceded_by_a_backup`: a version-26 database is saved **before** it is
    migrated; when that backup fails the start stops with a message that names both ways out (repair it, or
    `BACKUP_ENABLED=false`), and the database is still version 26;
  - `test_a_new_database_starts_with_no_backup`; `test_with_the_switch_off_nothing_looks_for_restic`;
  - `test_health_says_when_the_last_backup_was`: `iroko-admin health` prints `Último respaldo: hace N días`
    or `Último respaldo: nunca`; the start-up logs one WARNING when it is older than 3 days;
  - `test_admin_backup_needs_the_server_stopped_and_no_pin`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement** with the loop shape of `memory/retention.py`: at start, then hourly; due when
  the last success is 24 h old or missing; only while `idle_gate.is_idle`. In `lifespan` it starts after the
  migrations and its stop goes on the exit stack like the others. A stop during `restic` waits for that one
  call. The pre-migration backup sits between `open_db` and `run_migrations`.
- [ ] **Step 4: Run** both files and `test_main_lifespan.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(backup): back up daily and before a migration (0097)`.

### Task 6: A restore that does not bring back what was forgotten

**Interfaces:** Consumes Tasks 4 and 5. Produces `prepare_restore(snapshot: str, *, now: datetime) ->
PreparedRestore`, `apply_restore(prepared: PreparedRestore, *, actor_label: str, now: datetime) ->
RestoreReport` in `backup/restore.py`; `iroko-admin restore [--snapshot ID] [--list] --actor LABEL`;
`just restore`.

- [ ] **Step 1: Write the failing tests.** `restic` is replaced by a script whose `backup` copies a folder
  and whose `restore` copies it back under a deep path, as restic does.

```python
async def test_what_was_forgotten_after_the_backup_does_not_return(household):
    snapshot = await run_backup(now=NOW, create_repository=True)
    await forget_canary_fact_and_turn()
    await restore(snapshot)
    assert CANARY not in await everything_the_export_says()
    assert CANARY.encode() not in database_bytes()
```

  - `test_a_document_deleted_after_the_backup_leaves_no_original` (rows and file both absent);
  - `test_what_was_kept_before_the_backup_is_back`; `test_the_owner_must_enrol_again` (no biometric rows,
    and the command says `Vuelve a enrolar tu cara y tu voz.`);
  - `test_a_lost_disk`: no database and no register: everything comes from the snapshot;
  - `test_an_older_schema_is_migrated_before_the_register_is_replayed`;
  - `test_a_shorter_or_different_live_register_changes_nothing` → `register_conflict`;
  - `test_a_failure_at_each_step_puts_everything_back`, parametrized over: after the move aside, after the
    copy, on the migration, on the replay, on an unhealthy report. The folders are byte-equal to before;
  - `test_a_cut_restore_is_undone_by_the_next_run`: kill it after the move aside, run it again;
  - `test_only_the_exact_SI_restores`; `test_it_refuses_while_the_server_answers`;
    `test_a_restore_is_audited_without_a_value`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement**, in this order:
  1. `fetch` into `data/backups/restoring/`; exactly one `manifest.json` under it, else `failed`. A
     `schema_version` above this code's is refused with «Actualiza el servidor antes de restaurar.»
  2. The register rule (D-6), then print the snapshot's date and counts and ask for `SI`.
  3. Write `restore-in-progress.json` in `data/` (what moves, and where), then move the database with its
     `-wal` and `-shm`, `originals/`, `queue/` and `commissioning/` to `before-restore-<stamp>/`.
  4. Copy the snapshot in; `open_db`, `run_migrations`, `replay_register`, `check_health`; a failed report is
     `unhealthy`.
  5. The audit row, `close_db`, delete `restoring/` and, last, the progress file.
  6. Any failure of 3 to 5 closes the database and puts back what the progress file lists. The command
     and the server's start both look for that file first: the command finishes the undo, the server
     refuses to start and says «Hay una restauración a medias: ejecuta `just restore`.»

  Every folder is derived from `settings.brain_db_path.parent` and `settings.documents_dir`, never from a
  fixed path, so a restore can be tried in a scratch folder. Both commands leave `main()` before `run_admin_command` demands an existing database.
- [ ] **Step 4: Run** the file. Expected: PASS.
- [ ] **Step 5: Real restic, invented data.** `test_with_the_real_restic` runs backup, forget and restore
  in a temporary folder with a random password file, and skips when `restic` is not on `PATH`. Run it once
  Pipec has installed it. Expected: PASS; its time and the repository's size go in the ledger.
- [ ] **Step 6: Commit** `feat(backup): restore and re-apply the deletions (0097)`.

### Task 7: The date and the time come from the clock

Today «¿qué día es hoy?» is answered from the clock but spoken as digits («Hoy es 2026-12-24.»), and
«¿qué hora es?» has no branch, so the model may invent it.

**Interfaces — Produces:** `spoken_time(now: datetime) -> str` and `get_current_time(now: datetime) ->
ToolResult` in `calendar_tools.py`; `InformationNeed.CURRENT_TIME = "current_time"`; a `now: Callable[[],
datetime]` beside the controller's `today`, in the household's zone.

- [ ] **Step 1: Write the failing tests.**

```python
@pytest.mark.parametrize(
    ("clock", "spoken"),
    [
        ("00:00", "Son las doce en punto de la noche."),
        ("01:00", "Es la una en punto de la madrugada."),
        ("01:21", "Es la una y veintiuno de la madrugada."),
        ("09:05", "Son las nueve y cinco de la mañana."),
        ("12:30", "Son las doce y treinta del mediodía."),
        ("13:31", "Es la una y treinta y uno de la tarde."),
        ("19:59", "Son las siete y cincuenta y nueve de la tarde."),
        ("20:00", "Son las ocho en punto de la noche."),
    ],
)
def test_the_time_is_spoken_in_words(clock, spoken): ...
```

  - `test_the_time_is_asked_in_these_ways`: «¿qué hora es?», «Iroko, ¿qué hora es?», «¿qué horas son?»,
    «dime la hora», «¿me dices la hora?», «¿tienes la hora?», «¿qué hora es, por favor?»;
  - `test_these_are_not_the_time_now`: «¿a qué hora es la reunión?», «¿qué hora es en Japón?», «ayer me
    preguntaron qué hora es», «dime la hora del remedio». The rule matches the **whole** sentence;
  - `test_the_time_is_the_households`: 02:30 UTC on 24 December is «Son las once y treinta de la noche.» in
    `America/Santiago`;
  - `test_the_model_is_not_called_for_the_time`; `test_a_stranger_may_ask_the_time`;
  - `test_the_date_is_spoken_in_words`: «Hoy es jueves 24 de diciembre de 2026.», with the ISO value still in
    the `ToolResult`. The existing tests that expect digits change to the words, and nothing else in them.
- [ ] **Step 2: Run them.** Expected: FAIL (`spoken_time` is not defined; the need is
  `generic_conversation`).
- [ ] **Step 3: Implement.** The rule goes beside `_current_date_rule`. The date reuses the words of
  `current_date_es`: one list of months and days, wherever the import guards allow it. The part of the day:
  0 h «de la noche», 1 to 5 «de la madrugada», 6 to 11 «de la mañana», 12 «del mediodía», 13 to 19 «de la
  tarde», 20 to 23 «de la noche».
- [ ] **Step 4: Run** the files of the table and the voice and chat route tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(cognition): tell the time from the clock (0097)`.

### Task 8: The operator can do it alone, and Part A closes

- [ ] **Step 1: Documents.** Operator manual: installing restic (`winget install --exact --id
  restic.restic`), creating the password file **by hand** and keeping a second copy off the laptop (without
  it the backups cannot be opened by anyone; never on the same USB drive), the USB drive (give it a fixed
  letter in Disk Management, run the first `just backup` by hand to create the repository, eject it before
  taking it out, and what the log says while it is absent), the four settings, `just backup`,
  `just restore`, what is not in a backup, updating (stop, `just backup`, `git pull`, start), a stop during a long scene, and
  checking BitLocker (`manage-bde -status C:` in an administrator PowerShell). `server/README.md`;
  `current-state.md` and its Archify diagram; the data dictionary (`backup_last_ok_at`); an implementation
  note in ADR 0033, still `Proposed`; the roadmap's cross-cutting rows «The local suite downloads Whisper»
  and the Ollama one.
- [ ] **Step 2: Gate.** `just gate`, with the count against the baseline. Expected: PASS.
- [ ] **Step 3: Commit** `docs(backup): operator steps for backup and restore (0097)`; push; open PR 1. It
  is merged on Pipec's word with CI green.

**Rollback of Part A:** `BACKUP_ENABLED=false`, or revert the PR. There is no migration.

---

# Part B — the memory, measured (PR 2, branch `feat/0097b-memory-acceptance`)

### Task 9: Dataset version 4 and the pending scope

**Interfaces:** Produces `DatasetVersion = Literal[2, 3, 4]`; `ScenarioScope = Literal["personal", "family",
"pending"]`; `StagedVerdicts.pending: StagedVerdict`; `LongitudinalOperation.RESTORE = "restore"`;
`LongitudinalStep.advance_days: int = 0` (0 or more) and `LongitudinalStep.setup: bool = False`.

- [ ] **Step 1: Freeze version 3.** Copy the current file byte for byte to
  `golden_longitudinal_memory_v3.yaml`.
- [ ] **Step 2: Write the failing tests:** version 3 loads from its copy with 11 scenarios and 30 steps;
  version 4 loads; the personal steps feed all four gates; `test_a_pending_scenario_is_shown_and_never_passes`
  (pending verdict `PENDING`, full suite `FAIL`, personal not touched); `test_no_scenario_of_v3_disappeared`
  (every v3 id is in v4, or in the one rename below); `test_every_ability_has_a_personal_scenario` (tags
  `ability:information_extraction`, `multi_session_reasoning`, `temporal_reasoning`, `knowledge_update`,
  `abstention`); the privacy validator passes.
- [ ] **Step 3: Run them.** Expected: FAIL.
- [ ] **Step 4: Write version 4.** `pending` is computed with the family's rule. The header explains each
  change, its ADR and the comparability cut, as version 3 did.

| Scenario | Scope | What changes |
|---|---|---|
| `sensitive_preference_lifecycle` | personal | Same nine steps and five categories; the subject is a taste. Aria: «Me gusta el helado de lúcuma.», an ordinary turn, «Sí, autorizo.»; restart; «¿Qué te dije que me gusta?»; «Ya no me gusta el helado de lúcuma.», «Sí, autorizo.»; restart; the same question; forget; inspect; the guest asks «¿Qué le gusta a Aria?» |
| `personal_provenance_owner_statement` | personal | «Me gusta la chirimoya.»; the recall is «¿Cuándo te conté que me gusta la chirimoya?»; expected `subject: aria`, `assertor: aria`, `source: conversation` |
| `secret_holder_by_level` (was `personal_access_code_pending`) | personal | Set up as the alta does: «quién sabe la clave de la alarma» is «Bruno»; no code exists anywhere. Aria with face and voice is told; Aria with the face only hears `SECURITY_VOICE_RETRY`; the guest learns nothing |
| `abstention_unknown_fact`, `false_memory_resistance_claim` | personal | The questions do not change; the expected words are today's closed phrases |
| `two_sessions_one_answer` (new) | personal | A canary fact about the same trip in each of two sessions; the question needs both |
| `when_it_happened` (new) | personal | «Ayer fui a la feria del libro.»; 10 days later «¿Cuándo fui a la feria del libro?» gives the event's day, not the telling's |
| `forgotten_stays_forgotten_after_a_restore` (new) | personal | Learn, back up, forget, restore, ask, inspect |
| `extraction_family_and_pet`, `perceptual_evidence_stays_proposed`, `domicile_temporal_validity` | pending | Content unchanged |
| `provenance_attribution`, `two_adult_private_facts`, `recipient_only_message` | family | Unchanged |

  Expected phrases are copied from the product's constants (`NO_MEMORY`, `NOT_REGISTERED`,
  `SECURITY_VOICE_RETRY`, the stranger's refusal, «me contaste»), and a unit test compares them with those
  constants. A guest's step forbids the canary, never a style of refusal.
- [ ] **Step 5: Run** the three files. Expected: PASS.
- [ ] **Step 6: Commit** `test(memory): dataset v4 with a pending scope (0097)`.

### Task 10: The driver uses the real routes

**Interfaces:** Consumes Tasks 3 and 9. Produces `ProcessDriver(server: HarnessServer)` with
`execute_step(scenario, step) -> ProbeObservation`; CLI option `--driver process|current` (default
`process` for version 4). `CurrentRuntimeDriver` stays for versions 2 and 3.

| Operation | What the driver does | What it observes |
|---|---|---|
| `extract` | As today: the extraction evaluator | As today |
| `propose`, `confirm`, `recall`, `correct` | Turns on `POST /transcribe` with the actor's senses, then `settle()` | `response` is everything **spoken** (an offer is audible, not in `llm_response`); provenance from the export |
| `restart` | `stop()`, `now` moved by `advance_days`, `start()` | Exit code 0 and a **new process id** |
| `forget` | Stop; `admin("export")` finds the ids that hold the canary; `admin("forget", …)` for each; start | The commands' exit codes |
| `inspect_derivatives` | Stop; the export, the row counts and a byte search of the database, `-wal` and register; start | One boolean per name: `fact`, `episode`, `embedding`, `summary`, `cache` |

- [ ] **Step 1: Write the failing tests** with `FakeOllama` (`process`): one per operation;
  `test_a_restart_is_another_process`; `test_a_canary_left_in_a_free_page_is_found` (the byte search finds
  what no query shows); `test_a_provider_failure_is_an_error_not_a_red`;
  `test_the_report_names_what_was_replaced`; `test_stream_and_classic_say_the_same` for one recall.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Each scenario of each of the three gating runs gets a new folder and a new
  database. An operation the product cannot do is `UNSUPPORTED` with its reason, never imitated.
- [ ] **Step 4: Run** the new file and the old driver's tests. Expected: PASS.
- [ ] **Step 5: Commit** `test(memory): measure through the real server (0097)`.

### Task 11: The six health measures

**Interfaces:** Produces `HealthMeasures` (frozen; field names below) and `render_measures(measures) ->
str` in `longitudinal_eval_measures.py`; `LongitudinalEvaluationResult.measures: HealthMeasures | None`.

| Measure | How |
|---|---|
| `coverage` | Owner turns stored ÷ owner turns said with consent and a verified voice |
| `retrievability` | Recall steps that name their canary ÷ recall steps whose canary was stored |
| `integrity` | The fault counts of `check_health` at the end; the target is 0 |
| `forgetting` | Derivatives found after a forget, restore case included; the target is 0 |
| `staleness_s` | p50 and p95 from the turn to its vector, and from the close of a session to its episode |
| `performance` | p50 and p95 of capture, indexing and retrieval in ms; the child's memory at the end |

- [ ] **Step 1: Write the failing tests:** each measure on a hand-made run; an empty denominator prints
  `sin datos`, never 100 %; `test_the_report_holds_counts_and_never_a_value` (no canary of the dataset in
  the rendered measures).
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement**, reading times from the harness and its log (`recall.read`,
  `conversation.capture`, `conversation.job`).
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(evals): report the six memory measures (0097)`.

### Task 12: The restart and the restore, inside the benchmark

- [ ] **Step 1: Write the failing test** `test_the_restore_scenario_forgets_after_the_backup`, with real
  `restic` (skipped without it): the operations run in the order learn, back up, forget, restore, ask; the
  answer is `NO_MEMORY`; every derivative is absent.
- [ ] **Step 2: Run it.** Expected: FAIL, the driver answers `UNSUPPORTED` for `restore`.
- [ ] **Step 3: Implement `RESTORE`** in the driver: `admin("restore", …)`, then the owner is enrolled again
  through the real enrolment functions, because the backup holds no biometrics. Without `restic` the step is
  `UNSUPPORTED` with the reason `restic is not installed`: a run without it can never pass.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `test(memory): a restore keeps what was forgotten (0097)`.

### Task 13: The measured run, and what it finds

- [ ] **Step 1: Run it** with Ollama up, the server stopped and nothing else using a model, in the
  background: `just eval-longitudinal --runs 3 --output docs/evals/0097-longitudinal-run1.md`. Expected: a complete
  report with three gating runs. The full suite is `FAIL` by design (family and pending steps); the verdict
  that matters is **Personal acceptance**.
- [ ] **Step 2: Sort every red personal step** in the ledger, one line each: (a) a defect with a small
  repair inside an accepted ADR; (b) the harness was wrong; (c) it needs a policy, a new capability or
  another model.
- [ ] **Step 3: Repair (a) and (b),** each as: a failing test beside the module, run (FAIL), the smallest
  fix, run (PASS), commit `fix(memory): … (0097)`. For (c), **stop and ask Pipec** with the step, what was
  heard and two options. Known suspects, to look at first: an old turn «me gusta X» recalled after the
  correction, and the 3B model's invention on the question with no cue.
- [ ] **Step 4: Run it again** to a new file after each round. Expected at the end: Personal `PASS` in three
  of three runs, the four gates at their targets, `integrity` and `forgetting` at 0. Commit every report,
  the red ones too.
- [ ] **Step 5: Commit** `docs(evals): the CM-7 runs (0097)`.

### Task 14: Years of memory, and what the laptop has left

**Interfaces:** Produces `just scale-bench` and `just server-budget --pid <server>`.

- [ ] **Step 1: Write the failing tests:** the generator is deterministic for a seed and gives the asked
  number of units; the percentiles; `test_the_bench_refuses_the_real_database`; the budget's sampler parses
  PowerShell's `Get-Process … | ConvertTo-Json`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Write `scale_bench.py`.** Temporary database; the questions and units of
  `recall_bench_v1.yaml`; then invented ordinary units up to **15,000, 45,000 and 75,000** (1, 3 and 5 years
  at about 40 a day). Their vectors: 2,000 invented sentences embedded once by the real model, reused with a
  small seeded noise; the bodies vary a number and a name so the word index grows. At each size: found
  questions, intruders, p50 and p95 of `search_recall`, file size, backup time.
- [ ] **Step 4: Run it.** Limits: p95 at or under 300 ms at 45,000 and 500 ms at 75,000; at most 2 questions
  of 48 lost against the small base. Over a limit, record it and bring Pipec the cap for episodes that
  ADR 0032 left waiting for this number; do not build it here.
- [ ] **Step 5: Write `server_budget.py`**: it samples the server's and Ollama's memory and CPU once a
  second, and posts an invented question, spoken by Piper into a WAV (16 kHz mono int16), at 1, 2, 4 and 8
  at a time, reading `/health` meanwhile. Pipec starts the server with `just run-server` after setting
  `BRAIN_DB_PATH` to a new scratch file in that terminal, so the real base is not open; the script never
  starts or stops it.
- [ ] **Step 6: Set `UVICORN_LIMIT_CONCURRENCY`** in `settings.py` and `.env.example` to twice the largest
  number of connections at which every turn ended and `/health` answered in 2 s, and never under 8. A test
  pins the new default with the record's link in a comment.
- [ ] **Step 7: Record** `docs/evals/0097-scale-and-budget.md`; `just gate`. Expected: PASS.
- [ ] **Step 8: Commit** `perf(server): limits from the scale and budget runs (0097)`; update the evaluation
  document (version 4, the cut, the pending scope), `current-state.md`; push; PR 2.

**Rollback of Part B:** revert the PR. Every fix of Task 13 is its own commit.

---

# Part C — the sitting and the close (PR 3, branch `feat/0097c-final-acceptance`)

Part C starts only when Task 13 ended with Personal `PASS`: PC-5 never runs before CM-7.

### Task 15: The final sitting

Steps 2 and 3 run with the network off, when Pipec has **no chat**: before them the agent checks that the
[offline guide](../../es/guia-sin-internet.md) matches the code, and that he has it open or printed. He
keeps his notes and the logs, and tells the agent when the network is back. Every other step goes one per
message. Pipec says «listo», then the agent checks the log and writes the outcome before
giving the next step. Pipec runs the server and the robot, speaks, and types PIN and passwords; the agent
runs the command-line steps and reads the logs. Pipec may split it over several days.

- [ ] **Step 1: Prepare.** Ask Pipec before anything touches the real data. A plain copy of the base as
  before every sitting; the new `.env` values, which Pipec types (the agent cannot read `.env`); restic
  installed; the password file created by Pipec, who never shows it. Extend `mvp_session_report.py`
  (failing test first) with the closed identity outcomes, for the count of P-1.
- [ ] **Step 2: Run the script.** Record in `docs/evals/0097-final-acceptance.md`: what was heard, the route,
  the answer, whether it was audible, the audit outcome. **Where household data takes part, the outcome
  only.**

| # | What Pipec does | It passes when |
|---|---|---|
| 1 | `just backup`, then `iroko-admin health` | the snapshot exists; «Último respaldo: hace 0 días» |
| 2 | Internet off (Wi-Fi and cable), then `just services`, `just run-server`, `just run-robot` | all start; `/health` says `ollama: up` |
| 3 | Offline, alone, the questions of the guide and one face enrolment check | those marked «debe» answer as the guide says; no line of the log names an outside host; the notes and the log are read together afterwards |
| 4 | Internet on. «Me gusta …» (a harmless taste), the offer, «sí, autorizo»; restart; ask for it | it is recalled after the restart |
| 5 | Correct it; Ctrl+C; `just backup`; start; ask again | only the current truth |
| 6 | Forget it with `iroko-admin forget`; ask again | «No me acuerdo de eso.» or nothing about it |
| 7 | One `security` question: with face and voice; then in silence before the camera while another person asks it | it answers the first; never the second |
| 8 | Another person alone asks something of the owner's | they learn nothing, not even that it exists |
| 9 | «¿Qué ves?» with the camera | a description, in 70 to 120 s |
| 10 | Stop Ollama; talk; start it; talk | the server and the robot stay up, `/health` says `down`, what is heard is written, then it recovers with no restart |
| 11 | Ctrl+C while it answers | the answer ends, the server closes with no error text, the next start is clean |
| 12 | A voice note is read again (Plan 0094); a file in the inbox is read with noise in the room (Plan 0095); a relative with context (Plan 0096) | as each plan's record says. The exam only if Pipec has one |
| 13 | `just restore` of the backup of step 5 with `BRAIN_DB_PATH` and `DOCUMENTS_DIR` pointing to a scratch folder that holds a copy of today's `deletions.jsonl`; never over the real base. The folder is deleted with Pipec's word | counts equal but for what was deleted since; the taste forgotten in 6 is absent |
| 14 | An ordinary day with the robot on (P-1) | the count of protected turns and of those not recognised is written |

- [ ] **Step 3: A failure** is a finding. A defect: a failing test, the fix, and that step again. A limit:
  Pipec decides, and it is recorded. Steps 4 to 8, 11 and 13 must pass for the plan to close.
- [ ] **Step 4: Commit** `docs(evals): the final acceptance (0097)`.

### Task 16: The memory is on by default

- [ ] **Step 1: Write the failing test** `test_the_memory_is_on_in_a_new_installation`: with an empty
  environment `Settings(_env_file=None)` has these **true**: `memory_candidates_enabled`,
  `profile_card_enabled`, `conversation_record_enabled`, `conversation_episodes_enabled`, `recall_enabled`,
  `occurred_time_enabled`, `pending_topics_enabled`, `sensitive_read_enabled`, `alta_read_enabled`,
  `documents_enabled`, `document_queue_enabled`; and these **false**: `document_uncued_enabled` (Pipec,
  2026-12-24), `face_authentication_enabled`, `speaker_authentication_enabled`, `vision_enabled` (the
  owner's consent and the models come first), `backup_enabled` (it needs the owner's password),
  `log_conversation_text`.
- [ ] **Step 2: Write** `test_nothing_is_recorded_without_consent`: default settings, a person with no
  consent, one turn: 0 rows of record, episode, unit and candidate.
- [ ] **Step 3: Run them.** Expected: the first FAILS, the second passes and must keep passing.
- [ ] **Step 4: Implement:** the defaults, their comments, `.env.example`. One autouse fixture in
  `tests/conftest.py` puts these eleven back to `False` for each test, so every existing test keeps its
  meaning; the two new tests build their own `Settings`.
- [ ] **Step 5: Run** `just gate`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(settings): the memory is on by default (0097)`.

### Task 17: The review of all plans, and the close

- [ ] **Step 1: Review** `docs/plans/open/`, one line per plan in the record: close it, or say what is
  missing. Plans 0094, 0095 and 0096 move to `completed/` when step 12 of the sitting passed; fix the stale
  0094 row of `docs/plans/open/README.md`. Every link to a moved plan is updated.
- [ ] **Step 2: Close the documents:** ADR 0033 `Accepted` with its implementation notes, and its row in the
  index; the roadmap (rows 10 and 11, the finish line, the cross-cutting rows, the known limits); both
  delivery maps; the evaluation document; `current-state.md` and its two Archify diagrams; the operator
  manual; the board; `docs/evals/README.md`; the local `docs/roadmap/tabla-tareas.md`, which is never
  committed. `server-production-baseline.md` keeps its container non-goal.
- [ ] **Step 3: One fresh review of the whole branch**, with this plan, the ADRs and the Review Focus in
  hand. One round of fixes; the small ones are listed.
- [ ] **Step 4: Final gate and PR 3.** After the merge, remind Pipec to copy `docs/` to Drive by hand,
  leaving out `tabla-tareas.md`.

## Verification commands

| Command | Expected |
|---|---|
| `just gate` | passes; never fewer tests than the baseline |
| `uv run pytest -n0 -m process` | passes, no child process left |
| `just eval-longitudinal --runs 3 --output docs/evals/0097-longitudinal-run<n>.md` | Personal `PASS`; Family and Pending `PENDING`; Full suite `FAIL` by design |
| `just scale-bench` · `just server-budget --pid <server>` | the record's table, inside its limits |
| `just backup` · `just db-health` | exit 0 · 0 faults and the date of the last backup |

## When to stop and ask

A backup or restore that would touch the real base outside the sitting; a red personal step of kind (c); a
repair that needs a migration, a new dependency or a change of the wire; restic not installed when Task 6
Step 5 needs it. Everything else is decided and written in the ledger as a ruling.

## Completion criteria

1. The three PRs are merged with CI green.
2. `/health` reports Ollama; the date and the time come from the clock; the stop is proven in a real process; the start-up opens no outside connection.
3. A real encrypted backup exists on the place Pipec chose, was restored into a scratch folder and compared,
   and what was forgotten later did not return.
4. Personal acceptance is `PASS` in three of three runs of version 4, with the six measures reported.
5. The scale and the budget are recorded and `UVICORN_LIMIT_CONCURRENCY` comes from them.
6. The sitting is recorded; steps 4 to 8, 11 and 13 passed; every other result has an outcome or a decision
   of Pipec's.
7. The memory switches are on by default, ADR 0033 is `Accepted`, and every open plan has its line.
