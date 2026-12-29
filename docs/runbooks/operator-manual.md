# Operator manual

> **Status:** Canonical. Living day-to-day reference for running, isolating,
> and testing Iroko on the development PC. This is not a dated acceptance
> record — see [`p0-runtime-acceptance.md`](p0-runtime-acceptance.md) for
> that. When this manual and the code disagree, the code wins; update this
> file in the same change that changes behavior.

## 0. Fresh clone — from zero to running

Verified against the actual code and scripts (2026-08-26), not assumed.
`CONTRIBUTING.md`'s "Development setup" only covers `just setup` — treat
this section as the current source of truth for actually running Iroko,
not just contributing code to it.

**Outside the repo, nothing here automates these** — install them yourself
first: `git`, `uv` (≥0.6.0, `pyproject.toml`'s `[tool.uv] required-version`),
`just`, and **Ollama itself** (the application, not just its models). Python
3.12 does not need a separate install — `uv`'s `python-preference = "managed"`
fetches it.

```powershell
just setup                    # deps + pre-commit hooks + secrets baseline + Silero VAD (2.3 MB, bundled — see below)
Copy-Item .env.example .env   # NOT automated anywhere — do this manually
```

Edit the new `.env` — at minimum confirm `PIPER_VOICE` matches the voice
you're about to fetch below.

**Model downloads — verified one by one, each traced to its actual source
in the installed packages, nothing guessed:**

| Model | Auto? | How to get it |
|---|---|---|
| Whisper (STT) | Yes | Cached from HuggingFace on first call, offline after (`stt.py`) — nothing to run. Changing `WHISPER_MODEL` downloads the new model once on the next start (`medium` is about 1.5 GB), so start the server with internet that time |
| InsightFace (face) | Yes | ~300 MB, downloaded on first face detection/enrollment call (`vision/faces.py`) — nothing to run |
| Silero VAD | Bundled into `just setup` (2.3 MB) | Was previously a separate step — `just fetch-vad-model` still works standalone if you skipped `setup` |
| **Piper (TTS voice)** | **No — one command, run once per voice** | `just fetch-piper-voice` — wraps the official `piper.download_voices` module already bundled in the `piper-tts` dependency this project uses; source is `huggingface.co/rhasspy/piper-voices` (verified from the installed package's own code, not guessed). Defaults to `.env`'s `PIPER_VOICE`; pass `--voice <name>` for a different one, `--force` to re-fetch |
| Ollama models (chat/embed/consolidation/vision) | No — opt-in, multi-GB | `just services` only checks and reports `[MISSING]`; run `just pull-models` when you're ready to commit the bandwidth/disk — it pulls exactly the missing ones and is safe to rerun after a partial failure |

```powershell
just fetch-piper-voice        # once per voice — safe to rerun, skips files that already exist
just services                 # starts Ollama, reports which models are still missing
just pull-models              # opt-in — actually downloads the missing ones (can be several GB)
```

Once the server can actually boot and speak, set up the owner:

```powershell
just setup-personal status   # non-interactive: prints owner_count, credential_count, etc — safe to run anytime
just setup-personal          # the interactive wizard (requires run-server/run-robot stopped)
```

The wizard's exact prompt sequence (`personal_setup.py::run_personal_setup_wizard`):
`Owner name:` → `Child names (comma separated, optional):` → `PIN (6-12
digits):` (hidden) → `Confirm PIN:` (hidden) → a summary, then `Type SI to
confirm:` before anything is written. Owner + PIN alone is a complete setup:
a blank children answer creates no children, and only a comma separates two
names (`Ana María, Juan` is two children). The PIN format is checked before
anything is written, so a malformed PIN cancels the wizard with a message and
no entity exists. Re-running with the same PIN is a no-op; a different PIN
rotates the credential.

## 1. Starting the system

```powershell
just services       # Ollama + local models (skip if already running)
just run-server      # the "brain" — loads .env, binds loopback by default
just run-robot        # the "senses" — mic + speaker + webcam, talks to run-server
```

`just run-robot` needs a real microphone/speaker and, with face auth on, a
webcam. For headless iteration without the physical loop, use the tools in
§2 instead of the full robot.

First time only: `just setup` (dependencies + hooks), then
`just setup-personal` (owner, confirmed children, PIN — requires
`run-server`/`run-robot` stopped).

**Seeing what Iroko heard and says (debug, off by default).** The logs carry
only counts and timings — household content is never logged (Plans 0031/0032).
To read the actual texts on your own machine set `LOG_CONVERSATION_TEXT=true` in
`.env` and restart `just run-server` and `just run-robot`: both consoles then
print `Heard:` (the transcript) and `Spoken:` (each sentence sent to the voice,
including deterministic answers such as your own children). It prints to the console only,
never to `logs/server.log`, and startup logs a warning while it is on. Turn it
off when you finish, and do not say a PIN aloud while it is on
([Plan 0052](../plans/completed/0052-opt-in-conversation-text-log.md)). It prints what was
heard as heard, **a spoken secret included** (the record and the model never get it, the console does):
never on in a delivered robot ([Plan 0079](../plans/completed/0079-block-b-sensitive-read-and-spoken-secrets.md)).

**`LOG_CONVERSATION_TEXT=true` is a local, consented debug exception** (Plan 0080). Turn it on only
on your own machine, for a sitting in which the people who speak know the console prints their
words; set it back to `false` (and restart) when the sitting ends. Its console output is never
pasted into an issue, a chat, a plan or an evaluation record: to share what a sitting showed, use
`scripts/mvp_session_report.py` (closed values only) or write the outcome in words.

## 2. QA tools, by what they isolate

Iroko's real turn is `mic → STT → identity and controller → memory engine → LLM when the turn needs one → TTS → speaker`,
plus an HTTP boundary between the robot and the server. The controller decides before any model runs: a
question about the owner's data or about what was told before is answered from memory (a template, or wording
of what was found), and the LLM answers freely only in ordinary chat. Each tool below isolates one slice so a
problem can be localized without running the whole loop. The bare `mic → STT → LLM → TTS → speaker` chain is
only what `just test-pipeline` exercises as a smoke test of the three model seams.

| Tool | Command | Isolates | Needs server? | Needs `.env`? |
|---|---|---|:---:|:---:|
| `mic_test.py` | `just mic-test devices` / `just mic-test record --seconds 6 --api mme` | Capture auditor (Plan 0069): lists the inputs with their host API and native rate; shows the phrase to read (`--phrase` changes it), counts down and cues `>>> HABLA <<<`, then records the window the way the robot opens the microphone (`mme`) or through WASAPI in the device's native format (`wasapi`: every channel averaged, resampled with `soxr`); warns when the stream lost audio; reports peak, speech level, floor, SNR and clipping against the plan's targets; `--transcribe` runs the server's production Whisper options (stop the server first); `--save NAME` keeps the take under `project-history/calibration/stt/mic/` only, and an existing name is refused before recording unless `--replace` | No | Yes |
| `piper_test.py` | `uv run python scripts/piper_test.py --text ...` | Text → Piper TTS → speaker only | No | No |
| `pipeline_test.py` | `just test-pipeline` | Smoke test of the three model seams only, `mic → STT → LLM → TTS → speaker` (the mic is optional with `--text`); real model code, but no controller, identity, memory engine or HTTP, so it is not the real turn | No | Yes (Ollama) |
| `client_test.py` | `just test-client` | Full HTTP round trip through the real running server | Yes | No |
| `chat_test.py` | `just chat-test` | `/chat` text-only: contract, A/B isolation and, with the owner PIN (hidden prompt; Enter skips it), the continuity of the identified owner; interactive mode | Yes | No |
| `memory_test.py` | `just memory-test --session` / `--show-db` | Public voice channel + raw SQLite memory state | Yes (except `--show-db`) | No |
| `vision_demo.py` | `just vision-demo` | Webcam frame → `/vision/describe` (scene only, no identity) | Yes, `VISION_ENABLED=true` | No |
| `faces_demo.py` | `just faces-demo --see` | Webcam/photo → `/vision/respond` scene dialogue (still no biometrics) | Yes | No |
| `face_auth_demo.py` | `just face-auth-demo --enroll` / `--revoke` | The Plan 0029 admin endpoints — enroll/revoke the owner's face | Yes, owner+PIN configured | No |
| `manage_household_roles.py` | `uv run python scripts/manage_household_roles.py bootstrap-owner` | Local role bootstrap, direct DB, no HTTP | No | No |
| `iroko-admin health` | `just db-health` | The database's health (Plan 0085): `integrity_check`, foreign keys, the FTS5 index, orphans, units without a vector or of another model, rows outside the time format, the SQLite and `sqlite-vec` versions. Counts only, never a value; changes no row; no PIN; exit `0` when every fault count is 0, `1` on a fault (the report names it) | No, and the server must be stopped | Yes |
| `eval_chat.py` / `eval_consolidation.py` | `just eval-chat` / `just eval-memory` | Response/extraction quality against real Ollama — not `pytest`. `just eval-chat --mode stream` instead measures how often a streamed reply would drop to the fallback phrase (the plain-text contract, Plans 0056 and 0059) and how often a reply is not in Spanish (Plan 0064); it reports counts and rates, never model output | Needs `just services` | Yes |
| `diagnose_stream_protocol.py` | `just diagnose-stream` | Why a streamed reply drops to the fallback phrase (Plan 0057): runs the golden and public turns under variants that each remove or move one factor, in a seeded shuffled order, and reports failure shapes, an ablation read against a noise control, timings and whether a schema-constrained reply arrives spread over time. Counts only, never model output; `--runs`, `--seed`, `--variants`, `--structured-runs`, `--output`. The default 500 streams take on the order of an hour on a non-dedicated laptop (an estimate; the duration of the recorded run was not noted); exit `0`, `1` (a provider error, the report is still written) or `2` (Ollama not answering, nothing written) | Run it with the server stopped | Yes |
| `stt_probes.py` | `just probe-stt noise` / `just probe-stt first-turn` | Whisper on synthetic noise (empty, prompt echo or other text, read before the echo guard) and first-utterance accuracy over fresh processes (Plan 0056); loads the real models, so run it with the server stopped | No | Yes |
| `speaker_calibration.py` | `just speaker-calibration <action>` | Speaker-embedding calibration corpus and analysis (Plan 0047, PC-3A) — capture, embed, analyze, discard, cleanup; local only, never in the runtime | No (mic only for `capture`) | Yes for the recipe |
| `eval_longitudinal_memory.py` | `just eval-longitudinal` | Longitudinal-memory capability probe (multi-session recall, correction, cross-person privacy, deletion, provenance) against real Ollama, a real server in a child process and temp DBs — not `pytest` | Needs `just services` | Yes |
| `mvp_session_report.py` | `uv run python scripts/mvp_session_report.py --since 2026-11-09T10:00:00` | What a sitting did, one row per turn, read from `logs/server.log` (Plan 0080): time, request, characters heard, `need`, `status`, `source`, recall `route`, `when` (`told`, `happened` or `-`), recall outcome, hits and best distance. Closed values only: the log's message text is never read, so the table holds nothing anybody said. `--log` points at another log file; `--since` (ISO time, local time without an offset) is required and an invalid one exits 1. Use it after a hardware sitting to see which turns resolved to which route without opening the log | No (reads the log) | No |

Rule of thumb: audio sounds wrong → `mic_test.py`/`piper_test.py` first (they
need nothing else running). The answer is wrong but audio is fine →
`pipeline_test.py` (bypasses HTTP and the cognitive controller; it only shows
whether the three models work, not whether the household path does).
Something only breaks through the real server → `client_test.py`/`chat_test.py`.

What the Plan 0056 tools do **not** prove: `probe-stt noise` uses synthetic noise,
not your room, so a clean result does not show the echo guard works on real silence;
`probe-stt first-turn` uses Piper speech and isolates STT from the server's other
start-up work, so it cannot say whether *your* first utterance after a restart is
heard correctly (judge that by speaking it); and `eval-chat --mode stream` measures
the protocol on 120 repeated golden and chit-chat turns, a wide interval, not a
general reliability figure. `diagnose-stream` measures the generator for the configured
model, not the microphone → server → audio path, and its readings are exploratory
signals read against rules fixed in advance (see the
[Plan 0057 record](../evals/0057-stream-protocol-diagnosis.md)), never a cause.

### Speech-to-text profiles — CPU and GPU (Plan 0069)

The server ships with the CPU profile (`small`, `int8`, `cpu`), which needs nothing extra. Measured
on the owner's voice with the laptop's microphone (a 2 GB MX450, Ollama running beside it):

| Profile | Word errors (test half) | Median / p90 per clip, idle | Median / p90 with Ollama busy | VRAM |
|---|---|---|---|---|
| CPU `small` (default) | 15.4 % | 2.7 / 3.0 s | **8.7 / 15.3 s** | — |
| GPU `small` | 15.8 % | 0.9 / 1.2 s | 1.4 / 1.9 s | 0.7 GB |
| GPU `medium` (recommended) | **6.8 %** | 2.5 / 3.2 s | 3.0 / 4.0 s | 1.25 GB (1.8 GB used with Ollama) |

On the short answers («sí», «no», «autorizo»…, 35 reference words on the test half) `medium` misread 1 word
and the other two profiles 9 and 10: a small sample, but the intervals do not overlap. The CPU profile loses to Ollama because both fight for the same processor; the GPU does
not. To switch (the agent never edits your `.env`):

1. `uv sync --all-packages --all-groups --extra cuda` (adds the cuBLAS wheels; the code registers
   their folders itself and puts them on the process's `PATH`, so there is nothing for you to set).
2. In the server's `.env`: `WHISPER_MODEL=medium`, `WHISPER_DEVICE=cuda`,
   `WHISPER_COMPUTE_TYPE=int8_float16`. Use `WHISPER_MODEL=small` for the fast profile. Restart the
   server; the first start downloads the model if it is not cached.
3. To go back, set the three variables to `small`, `cpu`, `int8`. A GPU load that fails reports
   `cublas64_12.dll is not found` when the extra is missing.

Other settings of this plan: `WHISPER_TEMPERATURES` (default `[0.0]`: Whisper no longer re-decodes a
doubtful clip with random sampling, which took 14–48 s on some spontaneous clips and made the text
unrepeatable; the old list is `[0.0,0.2,0.4,0.6,0.8,1.0]`), robot `VAD_SILENCE_MS=1200` (a pause
inside a sentence closes the turn only past 1.2 s) and `VAD_UPLOAD_TAIL_MS=300`.
`WHISPER_HALLUCINATION_SILENCE_THRESHOLD` was removed (it did nothing with word timestamps off); an
old `.env` that still sets it keeps working.

**The «no te entendí» reply is off by default** (`WHISPER_UNCLEAR_LOGPROB` unset; the owner tries
`-0.9` in their own `.env`). Every clip logs one
`stt.confidence` line (no text): `avg_logprob`, `no_speech_prob`, `compression_ratio`,
`temperature`, `segments`, `clip_s`, `after_vad_s` and `unclear`. On 48 spontaneous clips the
doubtful ones were wrong only about half the time and rejecting the 6 lowest would have dropped 3 correct clips, so
no threshold met the plan's rule (at most 5 % of correct clips rejected, at least half of the errors
caught). In the live runs `-0.9` flagged one of the two murmured clips and none of the 30 real turns, but
it asks for a repeat on about one correct long clip in ten. Look at the logged figures after more real
use before making it a default.

**Microphone.** Speaking at 15, 30 or 60 cm from the laptop's array made no measurable difference
(18.0 %, 18.4 % and 19.4 % word errors with GPU `small` on the same 24 phrases); leave the Windows audio
enhancements as they are. Check the level of a new microphone with `just mic-test record`: target
a peak between −12 and −3 dBFS and a floor at least 30 dB under the voice.

### Speaker calibration — `just speaker-calibration` (Plan 0047, PC-3A)

A local, offline study harness — not part of the runtime and not speaker
recognition. Plan 0047 closed 2026-09-25 with a provisional PASS (see
[the plan](../plans/completed/0047-speaker-evidence-calibration-study.md)); the tool
stays for a re-run or for PC-3B calibration. Actions (one per call; PowerShell strips
quotes, so pass words unquoted):

| Action | What it does |
|---|---|
| `model-contract` | The only action allowed on the network: downloads the pinned ECAPA revision (~85 MB) into the gitignored cache and proves it loads offline |
| `capture` | Records one sample with the microphone (phrase shown, 3-2-1 countdown and beep). Needs `--class --subject --session --phrase --condition`. Rejects silent, clipped, too short or too long takes |
| `validate` | Checks the manifest, hashes, the corpus matrix and stray WAV files |
| `embed` | Computes one embedding and latency per sample, with the model id and WAV hash |
| `analyze` | Writes an aggregate-only report (`aggregate-report.md`); refuses to overwrite one |
| `discard` | Permanently deletes one participant's (`--subject`) or one sample's (`--sample`) data, after typing `delete` |
| `cleanup` | Deletes every private artifact after typing `delete`; keeps the model cache unless `--purge-model-cache` |

Privacy rules: the corpus lives only under `project-history/calibration/speaker/`
(gitignored); use letter pseudonyms (`impostor_a`), never names; report counts
and ranges only — no sample ids, file names or per-sample scores in chat or docs;
only consenting adults; an agent never records, imitates or replays a voice.

#### Short-answer study (Plan 0068, Part B)

The same tool measures whether a **short spoken answer** (1 to 2.5 s: «Sí», «Acepto», «Sí,
autorizo») passes the speaker check as often as a long phrase. It changes no threshold, no
enrollment and no runtime code: every variant is judged **at the fixed threshold 0.4834**. Pipec
runs every capture; an agent never records, imitates or replays a voice, and the private corpus is
deleted when the report is accepted (`discard`, then `cleanup` with the typed `delete`).

Four new classes carry the study, each with its own phrases and minimums (counts of samples):

| Class | Who and what | Phrases | Lower bound of a take | Minimum |
|---|---|---|---|---|
| `reference-short` | The owner, one quiet session, `quiet-near` only | `short-01` «Sí», `short-02` «Acepto», `short-03` «Sí, autorizo» | 1.0 s | 6 |
| `genuine-short` | The owner, the same words, at least 2 later sessions, the four conditions | `short-01..03` | 1.0 s | 24 |
| `impostor-short` | At least 3 consenting adults, live, the same words | `short-01..03` | 1.0 s | 18 |
| `replay-short` | Pipec plays a recording of the owner | `short-01..03` | 1.0 s | 6 |

A **long control** is captured too, because the Plan 0047 corpus was deleted: 6 `reference` and 6
`genuine` samples with `phrase-01..03` (lower bound 2.5 s as always). A short sample never fills a
long class minimum, and the reverse. `capture` still rejects silent, clipped and too-short takes.

```powershell
just speaker-calibration capture --class reference-short --subject owner --session short-ref-01 --phrase short-01 --condition quiet-near
just speaker-calibration capture --class genuine-short --subject owner --session short-gen-01 --phrase short-02 --condition quiet-far
just speaker-calibration capture --class impostor-short --subject impostor_a --session short-imp-01 --phrase short-03 --condition quiet-near
just speaker-calibration capture --class replay-short --subject owner --session short-rep-01 --phrase short-01 --condition quiet-near
just speaker-calibration capture --class reference --subject owner --session long-ref-01 --phrase phrase-01 --condition quiet-near
just speaker-calibration capture --class genuine --subject owner --session long-gen-01 --phrase phrase-02 --condition quiet-near
```

A `*-short` class takes only `short-NN` phrases and a long class only `phrase-NN`; the CLI refuses
the other combination. Replay samples use `--subject owner` (the voice being replayed) and the
conditions `quiet-near` or `quiet-far` only. Then, in this order:

1. `just speaker-calibration validate` checks the manifest, the hashes and the short-study matrix
   (counts per class, at least 2 genuine sessions, all four conditions, at least 3 impostors, every
   phrase covered).
2. `just speaker-calibration embed` computes the embeddings, and for every probe clip also the
   embedding of its **silence-trimmed** version. **Re-run `embed` after any capture or discard**:
   the analysis refuses a stale `embeddings.npz`.
3. `just speaker-calibration analyze` detects a short corpus by itself and writes the short
   report (`aggregate-report.md`; it refuses to overwrite one).

The short report compares, at the fixed threshold, **raw vs trimmed** probe clips (the clip as the
robot sends it, with its pre-roll and silent tail, against the clip with the leading and trailing
silence cut by a fixed energy rule) and **long-only vs long+short** references (the owner's long
phrases alone, against those plus the short confirmations). Each cell lists, per class, the total,
the clips accepted and the rate, the clips that were silent once trimmed, and the distance
minimum, mean and maximum (shown only for three or more clips). It also gives accepts by clip
length (1 to 1.5, 1.5 to 2 and 2 to 2.5 s) and the share of silence in the raw clips. Reading it:

- A variant is **eligible** only with **0 impostor accepts** on `impostor-short`. A variant with
  one or more is *not eligible* however well the owner does.
- With 0 accepts out of n impostor clips, the true false-accept rate is not shown to be zero: the
  rule of three bounds it at about 3/n at 95 % confidence (n = 18 gives about 17 %). The report
  states the sample size next to it.
- Genuine rates are **in-sample** (the owner's references and probes come from the same corpus), so
  they are optimistic.
- The result is a recommendation for a next plan (trim the embedding, enroll short confirmations,
  or keep asking for a longer answer), never a threshold change.

Privacy is as above: counts and ranges only, no sample ids, names or per-sample scores in chat or
docs. Use letter pseudonyms for impostors.

### CM-4 pre-measurement — `just cm4-corpus` / `cm4-voice-rate` / `cm4-embed` (Plan 0075)

The measurement before CM-4 is built: how often the owner's voice verifies, and whether the embedding
model separates Spanish. Offline, local, not part of the runtime; Pipec runs every capture. It changes
no setting, no threshold and no enrolment, and nothing under `server/src` or `robot/src`.

- `just cm4-corpus capture-conversation --session s1 --minutes 5` records one continuous raw take the
  way the robot opens the microphone (16 kHz, mono, int16); `segment` cuts it offline into the clips the
  robot would upload (the adopted 1200 / 300 / 400 policy); `annotate` plays each clip so you type one of
  five coarse phrase types (`short_answer`, `taste_statement`, `question`, `command`, `other`); `validate`
  checks the files and hashes; `cleanup` erases everything after you type `delete`. An agent never runs
  capture or annotate.
- `just cm4-voice-rate report --owner-id N` scores every clip against **your real enrolled voiceprint**
  and reports the verified rate by clip duration (`<1.5 s` / `1.5–3 s` / `>3 s`) and phrase type, per turn
  and per conversation, with a sub-1.5 s no-floor diagnostic (what would match if the 1.5 s floor did not
  exist — a measurement, not a proposal). Run it **with the server stopped**, and point `BRAIN_DB_PATH`
  at a **read-only copy** of `data/omnibot.db` placed under `project-history/calibration/cm4/`; the tool
  refuses any database path outside that folder, so the live database is never opened.
- `just cm4-embed report --model nomic-embed-text --model embeddinggemma:300m` embeds an invented,
  tracked Spanish fixture and reports within-group vs across-group cosine, the difference and the ROC-AUC
  per model. Run it **with Ollama up**; `ollama pull` only the models your RAM allows (each is measured in
  isolation). A 768-d model is a drop-in; a 1024-d model (bge-m3, qwen3-embedding) would need a migration
  to adopt, so it is a reference only.

Privacy: the corpus lives only under `project-history/calibration/cm4/` (gitignored); tracked records
carry counts, rates and the embedding fixture (invented canaries) — never a transcript, a phrase type
tied to text, a per-clip distance or any household datum. Delete the corpus and the database copy when
the record is accepted (`cleanup`, then confirm `git status` is clean under `project-history/`).

Scope: this only measures. Building CM-4 — the conversation record, the episode and candidate jobs and
migration 013 — is the **next** plan; [ADR 0027](../adr/0027-conversation-record-and-the-diary.md) stays
`Proposed` until it closes.

### Longitudinal-memory benchmark — `just eval-longitudinal` (Plan 0046; version 4 since Plan 0097)

An offline measure, not a `pytest` test. It runs the synthetic suite in
`tests/evals/golden_longitudinal_memory.yaml` (dataset version 4) against real Ollama and
throwaway databases, and never touches the configured production database. Each scenario is
played against a real server started in a child process; only the camera, the microphone's
recognizers and the speaker are replaced. Full rules:
[`docs/evals/README.md`](../evals/README.md) and the
[evaluation document](../architecture/longitudinal-conversational-memory-evaluation.md).

**Personal acceptance is not passed.** The three gating runs of version 4 are pending (Plan 0097,
2026-12-28: the laptop ran out of memory). The record of what was run is
[`0097-longitudinal-acceptance.md`](../evals/0097-longitudinal-acceptance.md).

The recorded CM-0 baseline (2026-09-08, `ac43c58`, exit `1`) is
[`docs/evals/0046-longitudinal-memory-baseline.md`](../evals/0046-longitudinal-memory-baseline.md):
extraction is the only live seam (p/r `0.25`, `FAIL` — no CM-0 gate), every
other operation is `unsupported`, all four frozen gates `FAIL`.

```powershell
just services            # Ollama up, the models pulled
# a gating run = no --only, --runs 3; the report is never overwritten
just eval-longitudinal --runs 3 --output docs/evals/0097-longitudinal-run1.md
```

1. **Preflight.** The runner pings `GET {OLLAMA_URL}/api/version`. No answer →
   it writes no report, closes resources, exits `2`.
2. **Isolated run.** Each scenario and run gets its own temporary folder and a freshly
   migrated database, used by its own server process; the folder is removed on exit.
   (`--driver current` plays versions 1 to 3 through the in-process seams.)
3. **Report.** Markdown under `docs/evals/`. Refuses to overwrite an existing
   file — rename (add a date) instead of deleting.

Exit codes: `0` full suite with every frozen gate passing; `1` valid full suite
with at least one failed or unsupported case; `2` bad dataset/config, unsafe path,
unavailable provider, incomplete run or internal harness error. A `--only` run is
non-gating and can never be `0` on the strength of the gates. In version 4 the family
and pending scenarios are not built yet, so the **full suite fails by design** and a full
run exits `1`: read the report's **Personal** verdict. Without restic the backup and
restore steps are `unsupported` («restic is not installed»).

**Scale and budget (Plan 0097).** `just scale-bench` times the recall search over years of
invented memory on a temporary database. `just server-budget --pid <server> --scratch-db <db>`
measures memory, latency and `/health` under turns at once, against a test server you started
yourself, with its database outside the repository; it starts and stops nothing. Results:
[`0097-scale-and-budget.md`](../evals/0097-scale-and-budget.md).

## 3. Security ladder — what Iroko can do at each tier

This is the actual, current state of progressive authentication (ADR-0008,
ADR-0009, ADR-0016). Each tier is strictly additive: a later tier never removes
an earlier one. The face is the daily way to identify the owner; the PIN is
optional and administrative, and when biometrics fail the recovery is local
administration on the server host, not a spoken step.

### Tier 0 — No authentication (default, unknown speaker)

Always available, nothing to turn on.

- **Can:** perceive mic/camera under existing local privacy settings,
  transcribe, hold bounded general conversation and speak through TTS. An
  unknown or ambiguous speaker keeps nothing between turns (ADR 0020): the
  turn is answered and forgotten, and it never touches the identified
  person's short-term session.
- **Cannot:** read, enumerate, or confirm personal/household memory;
  attribute a statement to the owner; mutate memory/identity/consent/
  credentials; control a device or the PC; enroll any biometric.
- A stranger asking *"¿quiénes son mis hijos?"* gets a non-disclosing
  denial — no name, no count, no hint the data exists.

### Tier 1 — PIN unlock (Plans 0025–0028, closed, real-hardware confirmed)

One spoken/typed local PIN issues one opaque, one-use grant (60 s TTL) that
authorizes exactly one `personal_protected_read` of `child_data` — nothing
else. Since Plan 0051 every grant is bound to the one operation named at unlock: the
robot's grant is always the read scope, a grant presented to the wrong operation is
refused **without being spent**, and "¿Quién soy?" and the "not connected yet"
household answer do not spend it either (only the children read does). The server log
shows `Owner grant refused: scope_mismatch` when that happens.

`POST /auth/owner/unlock` accepts four scopes: `personal_protected_read` (the default),
`biometric_admin`, and, since Plan 0060, `personal_memory_read` and `personal_memory_forget`.
The last two exist only as policy (nothing consumes them yet), so the robot never asks for
them and no spoken turn uses them; the endpoint still issues and echoes them, and an unknown
scope is a 422 whose body never contains the PIN.

```powershell
$env:ROBOT_OWNER_UNLOCK_PROMPT = "true"   # or set in .env
just run-robot
```

Prompts once at startup, via `getpass` — never echoed. Works with both
classic and streaming mode (Plan 0027 added streaming parity for the PIN
token; there is no start-time guard between `ROBOT_OWNER_UNLOCK_PROMPT` and
`ROBOT_STREAMING` — an older comment in `.env.example` claimed one existed,
corrected 2026-08-26; the robot has no start-time guard at all since Plan 0089
lifted the one between `ROBOT_STREAMING` and the server's `VISION_ENABLED`, see §4).
**Limitation, by design:** this proves possession of the local secret, not
the physical identity of the speaker. One-use scope and the short TTL are
the accepted mitigation. Under ADR 0016 the PIN is not the daily path: it stays
as an optional `strong` factor when a token is presented and as the credential
of local administration (enrolling and revoking biometrics over loopback).

### Tier 2 — Face evidence (Plan 0029, code/tests merged 2026-08-25; first
real-hardware proof of concept 2026-08-27)

```env
FACE_AUTHENTICATION_ENABLED=true          # server
FACE_AUTHENTICATION_MATCH_THRESHOLD=0.5815  # measured by Plan 0030
ROBOT_FACE_AUTH_ENABLED=true              # robot
```

Enroll with `just onboard` (§6 covers the full identity+PIN+face flow; `just commission` is the guided alta that also enrols the voice and closes the commissioning, see `server/README.md`) — it
prompts for the owner PIN, warns before capturing ("Mira a la camara..."),
and calls the same endpoint `just face-auth-demo --enroll` uses directly if
you need the standalone tool. Revoke with `just face-auth-demo --revoke`,
which really deletes the stored face profiles, not a soft flag. Both scripts
unlock for `biometric_admin` themselves (Plan 0051): the enrolment and revocation
routes refuse a read grant with 401, and an administration grant never answers a
protected question, so enrolling and then asking a protected question takes two
unlocks.

After enrollment, a protected question is answered from the webcam frame
attached to that same turn — no PIN needed for it. Two-or-more detected
faces is a hard denial that does **not** fall back to asking for the PIN (a
stranger sharing the frame would still overhear the answer). Since Plan 0054 a
face that matches another enrolled person is also a hard denial, even when a PIN
token is presented, and it does not consume that token.

Validated live 2026-08-27: `just onboard` enrolled Pipec's face, then
`just run-robot` correctly identified Pipec on a real streaming turn
(`Turn actor: status=identified role=owner ... evidence=1`) and answered
"Tus hijos son nala y martina." with no PIN. **This is one successful run
on one person's hardware, not a calibrated study** — no threshold tuning,
no false-accept/false-reject measurement, no lighting/distance/glasses
variation.

**Known gap, not closed:** no liveness/anti-spoofing — a photo of the owner
held to the camera identifies at assurance `basic`, enough for ordinary private
data. The calibrated real-camera study closed as Plan 0030 (provisional). See
[`current-state.md`](../architecture/current-state.md) for the full
disclosure.

### Tier 3 — Voice evidence (PC-3B, Plan 0053; raises assurance since Plan 0054; replay not defended)

A consented, local speaker check. It never identifies anyone on its own: it is
consulted only after the owner's face matched, and a verified voice of the same
person raises the face's assurance from `basic` to `strong` (Tier 4). A voice with
no owner face in the frame is never even embedded. Off by default.

Enable and enrol (server on loopback, owner and PIN already configured):

1. Put `SPEAKER_AUTHENTICATION_ENABLED=true` in `.env` and restart
   `just run-server`. Loading the model makes no request to `huggingface.co` (Plan 0097);
   `HF_HUB_OFFLINE=1` is only the way to prove it.
2. `just speaker-auth-demo --enroll` three times (5 s each, quiet room, normal
   distance). It asks for the PIN each time (it unlocks for `biometric_admin`) and keeps
   the audio in memory only.
   At least 3 references are required before any verification is attempted.
   The first call is slow (about 15 s) because it loads the model.
3. Ask a protected question through `just run-robot` with
   `ROBOT_FACE_AUTH_ENABLED=true`, so the turn carries your face. The server log
   shows `Speaker verdict: verified | unknown | unavailable` and the fusion outcome
   `Identity fusion: face_and_voice | face_only | backend_unavailable | ...`; no
   name, distance or score is ever logged. Without a frame the speaker is not
   consulted at all.
4. `just speaker-auth-demo --revoke` deletes the consent and **every** stored
   voiceprint (checked in SQLite: `voice_profiles` and active
   `voice_consent_grants` both 0). Revocation works even with the flag off.

Behaviour to expect: silence gives a 422 before the speaker check runs; a clip
shorter than 1.5 s gives `unknown` (the answer stays at `basic`); missing model
files give `unavailable` and a normal turn; enrolment returns 503 while the flag
is off. The threshold `0.4834` and the 1.5 s floor are **provisional**: Plan 0047
measured them in-sample on one owner, and **6 of 8 replay probes were accepted**,
so a recording of the owner can pass. Acceptance on 2026-09-29 (one owner, one
laptop microphone): 5 of 5 full-length genuine turns verified; impostors at
runtime, utterances between 1.5 s and 3 s and more than one acoustic condition
were not measured.

### Tier 4 — Face-default fusion (PC-4, Plan 0054, ADR 0016; accepted on real hardware 2026-09-30)

The face identifies the owner by default. A verified voice of the same person
raises the assurance; an optional PIN token is also `strong`. One deterministic
rule combines them, and no path adds a second authorization system:

| Evidence of the turn | Result | Assurance | Server log reason |
|---|---|---|---|
| Owner's face and a verified voice of the same person | answers | `strong` | `face_and_voice` |
| Owner's face only (voice unverified, muffled, or the backend down) | answers | `basic` | `face_only` / `backend_unavailable` |
| Optional PIN token, when the face did not identify | answers | `strong` | `pin` |
| Another enrolled person's face, or two or more faces (even with a token) | denies, token kept | — | `veto_other_person` / `veto_multiple_faces` |
| No face, unknown face, or a voice alone | denies | — | `no_evidence` |
| The face detector or the identity store failed | denies | — | `backend_unavailable` / `error` |

With the owner's face matched a presented PIN token is neither consulted nor spent, and the
robot attaches a frame on every turn while `ROBOT_FACE_AUTH_ENABLED` is on, so in practice
the PIN raises assurance only when the face fails (ADR 0016 §5/§6).

`basic` is enough for ordinary private data such as the child read. Reserved
categories (`security`: account numbers, passwords) need `strong`, but **no
reserved capability exists yet**, so that requirement is proven by policy tests
and cannot be tried on hardware. The denial text is always the same generic one;
only the server log (the fusion reason) and, for a reserved request, the authorization
audit row (`policy_id` `p0.5.assurance-required`) say why.

**Startup warm-up (Plan 0055).** With `FACE_AUTHENTICATION_ENABLED=true` and/or
`SPEAKER_AUTHENTICATION_ENABLED=true` the server loads the matching model while it
starts, before it reports ready, so start-up takes longer and the first protected turn
no longer pays for the load. With both flags off nothing is loaded and `torch` and
`insightface` are never imported. A failed warm-up only logs one warning (the exception
class, never its message) and the model loads lazily on first use, as before; for the
speaker model the 60 s load cool-down then applies, so a first turn within a minute of a
failed start degrades to `basic` instead of retrying. There is no startup deadline: a
blocked loader delays readiness. The earlier figures in this manual (about 15 s for the
speaker model; 8 to 13 s for the first protected turn on the development laptop, 2026-09-30)
are **historical, measured before the warm-up**. Hardware sample (Pipec, 2026-10-01, same laptop, face and speaker flags on, robot sending a frame): start-up took 9 s from `starting` to `ONLINE` (face model about 1 s, speaker model about 3 s, both inside start-up); the first protected turn after the restart (`face_only`; the speaker verdict was `unknown`) took 3.58 s end to end with no model-load line, against 8 to 13 s on 2026-09-30. One sample, not a controlled before/after: no run on `main` was made in the same session.

**Identity-store errors.** If the identity store raises an error while the face is being
resolved (matching, role, consent or label lookup), the face contributes no evidence and no
veto: one warning logs the exception class only, and resolution continues through the PIN
path. With no valid PIN token the actor is unknown and the usual generic denial is
returned instead of a server error; with a valid token the PIN still works. This guard
covers only the face lookups: it does not promise a graceful answer when PIN storage, the
authorization audit or the whole database is down.

**A face with no household role.** A face matched to an enrolled entity that has no
household role also vetoes, and a PIN token cannot bypass it (the conservative choice,
decision D-3 of Plan 0055). Such a profile is fixed through local administration, not from
a conversation.

The PIN is optional and administrative (loopback enrolment
and revocation); recovery when face or voice fail is `just face-auth-demo`,
`just speaker-auth-demo` or `just setup-personal` on the server host, never a
spoken step.

**Short-term continuity on a generic turn (Plan 0061, ADR 0020).** A conversation
turn that no protected branch claimed also names its speaker, by the face (`basic`)
or by a presented default-scope token that is only observed, never spent; the voice
is not consulted. An identified person gets one in-process session: the last
exchanges reach the next turn until 180 s pass without a written turn or 3000
characters are exceeded, another identified person replaces it, and an unknown or
ambiguous speaker suspends it for that turn without reading or erasing it. Nothing
is persisted and no durable memory opens. To follow it, read two server log lines
(closed reasons, never text): `Generic identification: identified | no_evidence |
veto_other_person | veto_multiple_faces | backend_unavailable | error (N ms)` and
`Continuity: started | continued | replaced | suspended | expired`. The face check
costs about 0.2 to 1.6 s on the development laptop (Plan 0061's acceptance). With
`MEMORY_ENABLED=false` none of this runs. `/vision/respond` is the public unknown
and neither reads nor writes the session. A restart forgets everything, by design.

**Known gaps, stated plainly:** a photograph of the owner still identifies at
`basic`; a photograph plus a recording of the exact question would satisfy
`strong` once a reserved capability exists. Replay and liveness are measured on
hardware, not defended. Pipec's real-hardware matrix (2026-09-30, one owner, one laptop
camera and microphone; [Plan 0054](../plans/completed/0054-face-default-identity-fusion.md))
passed the owner, muffled-voice, voice-recording-only, two-faces, covered-camera and
missing-voice-model cases; a phone-screen photo (3 attempts) and video (2 attempts) did not
identify, which says nothing about a better spoof; the optional PIN case was not run.

### Memory candidates and the memory dialogue (Plans 0062 and 0063, CM-3a, ADR 0021): on by default

A successful generic **voice** turn (classic or streaming `/transcribe`) can leave a
short-lived *memory candidate*: something the owner said about their own taste
("me gusta el mate"). It is not memory. A candidate lives for `MEMORY_CANDIDATE_TTL_SECONDS`
(24 h). On a later voice turn the robot **offers** to keep it, out loud, and only the owner's
spoken answer promotes it, through the one writer (`memory_writer.promote`), into a confirmed
fact. [Plan 0063](../plans/completed/0063-cm3a-memory-dialogue.md) added the offer and the answer
(closed 2026-10-16); the hardware acceptance is
[`0063-memory-dialogue-acceptance.md`](../evals/0063-memory-dialogue-acceptance.md). `/chat` and
`/vision/respond` never propose, offer or answer.

**What has to be true for a candidate to be stored**, in the order the server checks it, the
cheap steps before the expensive ones:

1. `MEMORY_CANDIDATES_ENABLED=true` (and `MEMORY_ENABLED=true`).
2. The sentence passes a closed Spanish grammar of first-person tastes (`me gusta`, `no me
   gusta`, `odio`, `prefiero`, ...). The grammar is conservative on purpose: the expected
   failure is **too few candidates**, not a wrong one. Questions, "me gusta que ...",
   plurals and diminutives of person or sensitive words, a contrast inside one taste ("todo
   menos el café", "prefiero el mate al café") and capitalized names are refused;
   `No, me gusta el mate` is a `likes` candidate by design; places and names in lower case
   rely on the topic set.
3. The speaker was identified by **face** on that turn, with no PIN token.
4. The **voice** of that turn's own clip verified against the same person (no clip, a clip
   under `SPEAKER_MIN_VERIFICATION_S`, another voice or a backend failure means no candidate).
5. One extraction at a time and at most `MEMORY_CANDIDATE_EXTRACTIONS_PER_HOUR` per hour: the
   extractor is one model call that sees only the user's words, with no retry (about 41 s on
   the shared development laptop, in the background after the reply was sent).
6. A pure classifier accepts the model's triple, both consents (face and voice) are still
   active, the policy allows `propose_personal_memory` (the decision is audited before the
   effect) and the store accepts it (not a repeat, the person under `MEMORY_CANDIDATE_MAX_LIVE`).

**Turning it on safely.** It needs both identity flags and an enrolled owner:

1. `FACE_AUTHENTICATION_ENABLED=true` and `SPEAKER_AUTHENTICATION_ENABLED=true` on the server,
   `ROBOT_FACE_AUTH_ENABLED=true` on the robot (a frame per turn), and the owner enrolled for
   **both** face and voice (`just setup-personal status` and Tier 2 and Tier 3 above; at least
   `SPEAKER_MIN_REFERENCE_COUNT` voice references). With a face only, every matching turn ends
   as `dropped (strong_unreachable)` and nothing is stored.
2. `MEMORY_CANDIDATES_ENABLED` is on by default (Plan 0097): check that `.env` does not set it
   to `false`, and start the server yourself. The settings are read at start-up. The log must show `Candidates reconciled at start-up: 0 expired`
   (switch on; the migration that creates the table is number 9).
3. Say one matching sentence with the owner's face in frame. The log should show
   `Candidate proposal: stored=1 dropped=0` and `Candidate insert: inserted`. To count without
   reading anything, run `uv run python scripts/inspect_candidates.py` (see *Counting what
   happened* below). Do not select `value_text` into a shared terminal or ticket: it is exactly
   what the owner said.
4. The offer and the answer need no further switch: with `MEMORY_ENABLED=true` and
   `MEMORY_CANDIDATES_ENABLED=true` the voice routes offer and listen for answers (next
   subsection).

**The dialogue: what Iroko says and what you answer.** With the switch on, a stored candidate is
offered on a **later** turn of the same person, as a second voice clip after the reply (classic
`/transcribe`: the same audio; streaming: one more audio event after the reply). The text the
robot returns is the reply only; the offer is not written to the conversation history. Iroko
speaks, in this order:

1. The offer, with the stored phrase in place of `{x}`: «Antes me dijiste que te gusta(n) {x}.
   ¿Quieres que lo guarde? Dime: sí, autorizo.» (a dislike says «que no te gusta(n)», a preference
   «que prefieres»). The statement names the value and the question dictates the short answer, so
   say it back: «sí, autorizo.» is enough (Plan 0066; until then the offer asked to repeat the
   value, and that long answer still works).
2. To accept, a closed verb **alone** is enough: `autorizo`, `autoriza`, `apruebo`, `aprueba`,
   alone or followed by `guardar`, `a guardar`, `guardarlo`, `a guardarlo` or `que guardes` («autorizo», «sí, autorizo.»,
   «apruebo, gracias», «autorizo guardar»). `guarda` and `guárdalo` also work alone, but **only
   after a leading «sí»** («sí, guarda», «sí po, guárdalo»), because «guarda» is an ordinary
   imperative. The value stays optional: «autorizo guardar el mate», «autorizo a guardar …» and
   «apruebo que guardes …» still work, and the value that you say **must match the open offer**
   (a different or garbled value promotes nothing). The answer also survives how Whisper writes
   it (Plan 0064): the third person, a leading «ya», «dale» or «po», a trailing «po» and
   «mi»/«mis» before the value («sí po, autoriza a guardar mi café»). Iroko says «Listo, lo
   guardé.» and the taste becomes a confirmed fact. Since Plan 0067 the words people actually say
   also work: `acepto` and `acepta` are long verbs like `autorizo` («acepto», «sí, acepto»,
   «acepto guardar»), `guárdala` is a short verb like `guárdalo` (only after a leading «sí»:
   «sí, guárdala»), and after a long verb the courtesy words `guárdalo`, `guárdala` and `sí` are
   accepted («sí, autorizo, guárdalo»). Since Plan 0068 the long verbs also take «que lo
   guardes» and «que la guardes» («sí, autorizo que lo guardes»), the exact words the retry below
   dictates.
3. To decline: `no autorizo`, `no apruebo` (also `no autoriza`, `no aprueba`), `no acepto` and
   `no acepta` (Plan 0067), `no lo guardes` and `no guardes` work alone. `olvídalo` and `bórralo` still need the value («olvídalo el mate»):
   alone they are ordinary speech. Iroko says «Está bien, no lo guardo.» and the candidate's value
   is erased.
4. If the owner already has a different confirmed taste for the same thing, Iroko says «No lo
   guardé: ya tengo guardado algo distinto.» and writes nothing.
5. If the owner's own open offer was found but could not be settled (a database or policy
   failure), Iroko says «No pude guardarlo ahora. Dímelo de nuevo en un rato.» Nothing was
   written; answer again later.
6. **The retry (Plan 0068).** If your **face** is recognized and your open offer is the one your
   words answer, but the **voice check failed** (a short «sí, autorizo.» often does), Iroko says
   «No reconocí bien tu voz. Dímelo un poco más largo: sí, autorizo que lo guardes.» and the robot
   listens once more in reply mode. Say the longer sentence it dictates. Nothing was saved,
   audited or moved, and the 60 s window is **not** extended, so answer inside it. If you have
   revoked the voice consent there is no retry (the voice could never verify): the message is
   ordinary conversation, as before. In the log it is `Candidate answer: voice_retry`.

A bare «sí» (also «ya», «dale» or «po» alone), «guarda», «guárdalo» or «guárdala» without a leading «sí», and
a verb with a **different** value promote nothing: the message is ordinary conversation. A valueless
answer resolves the offer only when **exactly one** offer of yours is open inside the 60 s window
(zero or more than one: ordinary conversation). The short verbs (`guarda`, `guárdalo`, `olvídalo`,
`bórralo`) followed by a value need an article before it («guarda el mate»), so «guarda silencio»
or «olvídalo, no importa» never count.

**The rules around it.**

- **The turn must be long.** The offer needs the voice check of that turn's own clip, so the
  turn that carries it should be a full sentence of about 3 s or more. A short turn («hola»,
  about 1.5 s) usually fails the voice check, logs `Candidate offer: voice_unverified` and
  offers nothing; the candidate waits for a better turn.
- **One offer at a time per person**, and the answer window is `MEMORY_CANDIDATE_ANSWER_SECONDS`
  (60 s). After it the candidate returns to `proposed` and can be offered again, at most
  `MEMORY_CANDIDATE_MAX_OFFERS` (2) times; after the second offer it lapses unanswered.
- **Face and voice of the same person**, on the clip of the answering turn too. With another
  voice, no face or two faces the message is ordinary conversation, byte for byte: Iroko
  never says whether an offer exists. **One exception since Plan 0068:** when the owner's face is
  recognized and the voice alone failed, the retry above is spoken instead, which reveals that an
  offer is open; anyone speaking in front of the owner's face hears it too (an offer already
  spoken aloud in the room), and it writes nothing. A token, another person's face or no open
  offer still get ordinary conversation. The cost of that check (about 3 to 4 s over the
  speech-to-text, no model call) is paid by every message that has the shape of an answer, with
  or without an open offer. Since Plan 0066 that includes a bare «autorizo» or «sí, guarda» in
  ordinary conversation with **no open offer**: it costs those 3 to 4 s, saves nothing and gets an
  ordinary reply.
- **A recording is not defended.** Nothing in the answer proves it is live (ADR 0016 §9). Since
  Plan 0066 a recording of you saying «autorizo», played with your face in front of the robot
  inside the 60 s window of an open offer, would promote that offer without knowing its value
  ([ADR 0021](../adr/0021-memory-candidates-and-the-canonical-writer.md) decision 9).
- **The robot listens to the reply in its own mode** (Plan 0067, robot streaming mode only; see
  *Listening for the reply* below). The classic route and the robot's classic path are unchanged.

**Listening for the reply (Plan 0067, robot streaming mode).** When the offer was actually
spoken, the stream's `done` event says so (`expects_short_reply: true`) and the robot listens
**once** in a reply mode: it waits longer for the end of your speech, so a pause inside
«sí… acepto» stays one clip, and it gives up sooner if you say nothing. Then it goes back to
normal listening. Two robot settings (in the robot's `.env`, read at start-up; defaults in
`.env.example`), first values to be tuned on hardware, not measured ones:

| Variable | Default | Effect |
|---|---|---|
| `VAD_REPLY_SILENCE_MS` | `1600` | Silence that ends the reply (normal listening: `VAD_SILENCE_MS`, 1200). Raise it if a pause inside the answer still cuts it in two; lower it if the robot waits too long after you finish. The clip that is uploaded is trimmed back to the normal tail, so a longer value does not make the voice check worse |
| `REPLY_WAIT_S` | `15` | Seconds to wait for you to start the reply (normal listening: 30). If nothing is heard the robot returns to normal listening by itself and the offer stays open until its 60 s window ends |

The reply is an ordinary request with one extra form field, `short_reply=true`, whose only effect
is a fixed list of hotwords for the speech-to-text (`sí`, `no`, `acepto`, `autorizo`, `apruebo`,
`guárdalo`, `guárdala`; `SHORT_REPLY_HOTWORDS` in `server/src/server/stt.py`). It changes nothing
about who may answer, the open-offer lookup or the words accepted: a reply that is not an answer
(«¿qué día es hoy?») is answered as in any turn. An older robot ignores the hint and an older server
never sends it; both keep working. In the log a reply turn looks like any other turn: the same
`Speaker verdict`, `Identity fusion` and `Candidate answer` lines, and `Speaker verdict` is
unchanged (a `unknown` on a short clip is still the voice check, not a listening problem; since
Plan 0068 its `gate` and `distance` fields say why, and the retry above answers it). The log has no line for reply mode itself.

**Known limits, measured on hardware** (outcomes in
[`0063-memory-dialogue-acceptance.md`](../evals/0063-memory-dialogue-acceptance.md), one owner,
the shared laptop, no homelab):

- The explicit answer was parsed **2 of 4** times in the Plan 0063 acceptance: Whisper `small`
  writes «autoriza a guardar …», «sí po, …» or «mi» before the value. Plan 0064 widened the
  grammar for exactly those writings, and Plan 0066 made the value optional because a word
  inserted inside it was what failed (the answer that repeated the value was understood 1 of 2
  times in the Plan 0064 session; the first Plan 0066 session promoted 1 of 2; the other fell to
  ordinary conversation). The short answer and the reply mode are **not yet measured on
  hardware**: their acceptance counts are pending until Pipec runs Task 6 of Plan 0066 and Task 8
  of [Plan 0067](../plans/completed/0067-reply-listening-mode.md). The retry of Plan 0068 and the
  short-clip speaker measurement (Part B, above) are pending the same way. When an answer is still
  not understood, it falls through to ordinary conversation and nothing is written (the safe
  direction); say it again, slowly, or wait for the second offer.
- On a message that only has the *shape* of an answer (another voice, or no open offer), the
  language model used to say it saved something. **It did not.** Since Plan 0064 the robot
  replaces any model sentence that claims to have saved, registered or noted something with
  «Eso no lo he guardado.» (a bare «Anotado.» is left alone). Only the lines below prove a
  write.
- About 2 of 12 turns were answered partly or wholly in French. Since Plan 0064 every prompt asks
  for Spanish (the last block of the master prompt and the streaming contract) and the robot
  speaks tuteo everywhere; `just eval-chat --mode stream` reports the *Not in Spanish* count.
- The first chat turn after Ollama starts can fail while memory is short (the stream speaks its
  fallback phrase); warm the model first, with one ordinary sentence after the start. Since Plan
  0064 the server logs one warning at start-up when Ollama does not answer `/api/tags`; it does
  **not** detect this cold-start failure, because a model that is still loading answers
  `/api/tags`.
- Replay (a photo plus an earlier recording) was not measured.

**Reading the log.** Every line carries closed reasons, never a value, a transcript or an
exception message. `logs/server.log` is JSON Lines (one object per line: `ts`, `level`, `logger`,
`msg` and the structured fields), so `msg` holds the text in the table.

| Line | Meaning |
|---|---|
| `Candidate proposal: dropped (<reason>)` | The attempt ended early. Reasons: `gate_no_match` (no taste in the sentence; the usual case, no voice check and no model call), `not_a_taste`, `negation_unsupported`, `sensitive_topic`, `strong_unreachable` (no face actor, voice not verified, or a consent revoked), `busy`, `budget`, `denied` (switch off, model unreachable or malformed JSON, or the policy or its audit row refused) |
| `Candidate proposal: stored=N dropped=M` | The attempt reached the model. The reasons of the dropped triples (`gate_mismatch`, `not_grounded`, `sensitive_topic`, `not_a_taste`, `duplicate`, `capacity`, ...) are in the structured `reasons` field of that record, not in the message |
| `Candidate insert: <status>` | `inserted`, `duplicate`, `capacity` or `disabled` |
| `Candidate promotion: <outcome>` | The writer's own line: `promoted`, `already_present`, `contradiction`, `not_offered` or `denied`. It appears only after a spoken «sí, autorizo.» (or the long form that repeats the value) |
| `Candidate offer: <outcome>` | `offered` (the offer was spoken after the reply), `voice_unverified` (a candidate waited but the voice of that turn's clip did not verify as the same person, so nothing was offered) or `not_offerable` (the candidate lapsed or was taken between the check and the reply) |
| `Candidate answer: <outcome>` | The result of a spoken answer to an open offer: `promoted`, `already_present`, `contradiction`, `not_offered`, `denied` (the writer's outcomes, repeated), `rejected` (the owner declined) or `voice_retry` (Plan 0068: the face named the owner but the voice did not verify, the retry phrase was spoken and nothing was written; the line carries the candidate id only) |
| `Candidate offer failed (...)` / `Candidate answer failed (...)` | A warning (an error when the failure is not an operational class) with `error_type` and `site`, the file, line and function; never a message or a value. On an answer failure the owner heard the fixed failure phrase |
| `Speaker verdict: verified \| unknown \| unavailable` | Every voice check of the turn, offers and answers included. `verified` is the only verdict that lets an offer or an answer through; `unknown` is another voice, a very short clip or fewer than `SPEAKER_MIN_REFERENCE_COUNT` references; `unavailable` is the speaker model or its backend failing. Since Plan 0068 the record also carries `clip_s` (the uploaded clip's seconds, one decimal), `distance` (to the owner's references, three decimals; **absent** when none was computed, never 0) and `gate` (the first reason the verdict was not `verified`: `ok`, `energy`, `duration`, `references`, `distance`, `consent`, `role` or `unavailable`). Read an `unknown` on a short answer by its `gate`: `distance` with a `distance` just above 0.4834 is a clip that nearly passed; `duration` or `energy` means the clip never reached the model (shorter than `SPEAKER_MIN_VERIFICATION_S`, or no voiced energy); `references` means too few stored references. Never audio, a name or a value |
| `Identity fusion: <reason>` | Whom the turn is attributed to; `face_and_voice` is the only reason that can answer an offer, `face_only` or `no_evidence` mean the message went on as ordinary conversation |
| `Candidates voided at start-up: N` | Start-up with the switch **off**: N live candidates were erased |
| `Candidates reconciled at start-up: N expired` | Start-up with the switch **on**: N lapsed candidates were erased |
| `candidate.extraction_failed`, `candidate.enrolment_check_failed` | A warning with an `error_type`: the model call failed, or the consent read failed and the step was denied |
| `candidate.proposal_error` | A warning that carries `error_type`, `error_file`, `error_line`, `error_function` and `stored`: an unexpected failure in the background task, located but never quoted. The user's reply was already sent |

`aiosqlite` is held at `WARNING` because at `DEBUG` it prints statement parameters, which
would put a stored value in the log.

**Rolling back.** Either of these leaves no live candidate value in the database file:

- set `MEMORY_CANDIDATES_ENABLED=false` (and restart the server; settings are read at start-up).
  From the first turn after that start nothing is proposed, **offered or answered**: the voice
  routes inject neither the offer nor the answerer, so an answer-shaped message is ordinary
  conversation and the actor is not even resolved for it. The start-up logs
  `Candidates voided at start-up: N`, erases the values and truncates the write-ahead log; or
- with the server **stopped**, run `uv run python scripts/scrub_candidates.py data/omnibot.db`.
  It prints `Voided N live candidate(s)`, exits `0` when none remains (also for a database
  with no candidate table yet) and exits `1` when it could not scrub the file or truncate its
  log because another process holds it.

Facts already confirmed by a spoken «autorizo» are not candidates and stay in the
database; rolling back does not erase them.

**Counting what happened, without seeing a sentence.** With the server running or stopped (it
opens the file read-only):

```text
uv run python scripts/inspect_candidates.py
uv run python scripts/inspect_candidates.py path/to/omnibot.db
```

It prints one line per kind of count and never a value, a name or a transcript:
`candidates:` the number in each status (`proposed`, `offered`, `confirmed`, `rejected`,
`expired`, ...); `audit <action>:` the `allowed`, `denied` and `requires_confirmation` rows
of the three memory steps (`propose`, `read`, `confirm`); `confirmed facts:` the active
personal tastes that carry who confirmed them; and `missing tables:` when the file predates a
table, so a row of zeros is never mistaken for "nothing happened". Without a path it reads
`BRAIN_DB_PATH`. It exits `1` when the file does not exist or cannot be read.

**WARNING: never use `just reset-db` for this.** It deletes the **whole** database after a
backup: face and voice enrolments, the PIN, household data and every memory, not just the
candidates. To cancel what the dialogue left behind use the switch and
`scripts/scrub_candidates.py` above.

**`just reset-db` and backups.** `just reset-db` first runs `scripts/scrub_candidates.py`
(voids the live candidates, overwrites their bytes, truncates the log) and only then copies the
file to `data/backups`. When the scrub exits `1` it stops with `database was NOT copied`: close
whatever holds `data/omnibot.db` (an SQLite browser, a second server) and run it again.
The 14 backups that existed on 2026-10-15 predate migration 009 and hold no candidate table.
The connection runs with `PRAGMA secure_delete = ON`, so a resolved candidate's bytes are
overwritten, and a checkpoint that cannot finish is retried at the next store entry and
hourly; a start-up always truncates the log.

### The profile card and «¿qué sabes de mí?» (Plan 0074, CM-5a, ADR 0026): on by default

With `PROFILE_CARD_ENABLED=true` (and `MEMORY_ENABLED=true`) the robot reads back what it holds
about the person it is talking to, in two ways, on the classic and the streaming voice routes only
(`/chat` and `/vision/respond` never read it):

- **The card.** On every generic turn whose speaker was identified **by face** at `basic` or more
  (no PIN token, the voice is not consulted), a block of at most 600 characters goes into the
  system prompt: the preferred name, the form of address (only `usted` is said to the model: it
  already demands tuteo, and a «Trato: tú.» line made the 3B model answer «Tú, bien.») and up to 12 tastes
  (`likes`, `dislikes`, `prefers`), newest first. It holds only the owner's own `personal` rows of
  `normal` sensitivity; nothing about relatives, partner, children, pets, health, location or
  anything private. Each value is cleaned to one quoted line, so a stored taste cannot read as an
  instruction. `PROFILE_CARD_POSITION` chooses where it sits: `with_memory` (default, next to the
  memory block) or `before_language` (just before the language rule, which stays the last block).
  A second face in frame, an unknown speaker or a token speaker gets no card.
- **The question.** «¿Qué sabes de mí?» (and «sabe», as the speech-to-text sometimes writes it),
  «¿qué te he contado?» and «dime qué recuerdas de mí» are
  answered by the controller, not by the model, with a fixed template that lists what the card
  holds («Esto es lo que sé de ti. Te llamo …. Me has dicho que te gusta: …»; the form is said
  only as «Te trato de usted.», since tuteo is the default), or
  «Todavía no me has contado cosas que pueda recordar.» when it holds nothing to say. An unknown speaker
  and an identified person the policy refuses hear the same phrase («Todavía no puedo confirmar
  quién eres para contarte lo que sé de ti.»), so the answer is no oracle; a failing audit or
  database gets its own short phrase («Ahora no puedo revisar lo que sé de ti.»). The summary
  reaches the wire's `llm_response` (it goes to the owner's own robot) but the opt-in spoken-text
  log (`LOG_CONVERSATION_TEXT`) shows only the marker «resumen del perfil».

Every read evaluates `read_personal_conversation_memory` for the person's own data and writes **one
audit row before the read** (one per identified turn; a denial is audited too, except for a token
speaker, who never reaches the policy). A failing audit, a denial or a database error means the turn
is answered without a card, never a failed turn. The log carries closed reasons only (`not_asked`,
`denied`, `audit_failed`, `unavailable`), never a value. To count the rows without reading a
value: `uv run python scripts/inspect_candidates.py` (the `audit read_personal_conversation_memory:`
line; the spoken offer's own read step writes rows under the same action and turn id).

**Turning it on.** The card shows what the import (Step 0) or the spoken dialogue stored, so load
the owner's `preferred_name`, `address_form` and tastes first (the alta, below, or `just admin add
likes`). The switch is on by default (Plan 0097): check that `.env` does not set
`PROFILE_CARD_ENABLED=false`, start the server yourself, and ask «¿qué sabes de mí?» with the
owner's face in frame. The person who commissions the robot verifies it by asking (the readiness capability
`answer_profile`, below).

**Known limit: `usted`.** With `address_form = usted` the card says «Trato: usted.» while the language rule of the
same prompt demands tuteo, and `qwen2.5:3b` answered incoherently on Pipec's hardware (2 of 2 turns; coherent
again with `tu`). Keep `tu` until the language rule follows the form (a separate plan). The spoken summary
still says the stored form.

**Measured on hardware (2026-10-28, [record](../evals/0074-profile-card-acceptance.md)).** The card adds about 0.2 s to
the first audio; `PROFILE_CARD_POSITION=with_memory` (the default) beat `before_language`, which made the model open
every reply with «Tú, …» and never use the name.

**Rolling back.** `PROFILE_CARD_ENABLED=false` and a restart: every prompt, response and wire field
is byte-identical to a build without the card, and the question is ordinary conversation again.

### The conversation record and the diary (Plan 0076, CM-4, ADR 0027): on by default

With `CONVERSATION_RECORD_ENABLED=true` (and `MEMORY_ENABLED=true`) **and the owner's
`conversation_storage` consent**, Iroko keeps the **text** of every voice conversation, never audio
or frames, in the same SQLite file as the rest (so the disk encryption, the backup and the deletion
are the database's). Nothing is ever read back by voice or put into a prompt: an architecture guard
keeps the record away from every route, prompt and controller.

- **What is recorded.** Each spoken exchange of the classic and the streaming voice routes, as
  `{at, heard, said, voice, cid}`: what the speech-to-text heard, what the robot said (the fallback
  phrase included) and the turn's voice verdict. A fixed reply carries the speaker the controller
  resolved for it (a protected household question keeps the owner), and `not_checked` only when
  it resolved none («¿qué fecha es hoy?»). Not recorded: the «repite, por favor» of unclear speech,
  the camera cue and `/vision/respond`, `/chat`, and the memory offer phrase.
- **Whose turn it is.** `verified` only when the owner's **face** is in frame **and** the voice of
  that turn's own clip verifies against the owner (the check of the memory candidates); `not_verified`
  for the owner's face with a voice that did not verify; `not_owner` for anyone else, a token, two
  faces or no face (the voice is not even computed). A recording of the owner's voice alone never
  makes a turn the owner's.
- **Segments.** A conversation ends after `WORKING_MEMORY_IDLE_SECONDS` (180 s) of silence; a
  segment holds at most `CONVERSATION_SEGMENT_MAX_TURNS` (60) exchanges and
  `CONVERSATION_SEGMENT_MAX_BYTES` (64 KiB), and a longer conversation continues in a segment linked
  to the previous one. A segment with at least one `verified` turn is **eligible**.
- **Retention.** A closed eligible segment is kept `CONVERSATION_RECORD_ELIGIBLE_DAYS` (365), any other
  `CONVERSATION_RECORD_INELIGIBLE_DAYS` (30). The hourly retention run deletes expired segments and,
  while the record is over `CONVERSATION_RECORD_MAX_TOTAL_MB` (200), the oldest closed ones (not
  eligible first); it runs whatever the switch says.
- **The diary.** With `CONVERSATION_EPISODES_ENABLED=true` too, a background job (every
  `CONVERSATION_JOB_INTERVAL_S`, 120 s; also at start-up, which closes a segment a stopped server
  left open) writes, **only while nobody is talking**, one short summary (at most
  `CONVERSATION_EPISODE_MAX_CHARS`, 600) of each closed eligible segment from the owner's verified
  turns only. It shares the candidates' extraction limiter and gives up after 3 failed attempts. The
  summary is `personal`, classified by the model (`normal` for daily life: family, outings, meals,
  activities, plans and tastes; `private` for the intimate: partner, sexuality, conflicts, money,
  secrets; `medical`, `location`, `security`), expires and is deleted with its segment. Candidates
  still come only from the live path. Recall (Plan 0078, below) reads the `normal` summaries.

**The consent.** The alta's close step shows [the notice](../legal/conversation-notice-v1.md) and
asks for it. On a robot whose alta is already closed (Pipec's), grant it with the server stopped:
`just admin conversations consent-grant` (it shows the notice, asks `SI` and the owner's PIN).
`iroko-admin` never migrates a database: after an update that brings migration 013, **start the
server once** (it migrates at start-up), stop it, and only then run `consent-grant`; otherwise it
answers «La base de datos no está en la última versión». Copy `data/omnibot.db` (and its `-wal`, if
present) to a backup before that first start. Revoking (`consent-revoke`, same PIN) stops the record and **deletes every segment and every summary**.

**Reading it.** `just admin conversations list` prints one line per segment (number, start, end,
exchanges, bytes, eligible, diary status), never a text, with no PIN. `export --out DIR [--id N]`
writes one readable `conversacion-<N>.md` per segment under the PIN; **delete the files after
reading them**. `delete --id N` removes one segment and its summary. Every operation but `list`
writes one `admin_audit` row (`grant`/`revoke` on `conversation_consent`, `export`/`delete` on
`conversation_record`), never a text; a wrong PIN is audited as `refused`.

**Logs.** `conversation.capture` (outcome `recorded`, `disabled`, `no_owner`, `no_consent`, `failed`,
the verdict and the turn id) and `conversation.episode` (`written`, `skipped`, `busy`, `retry`,
`failed`, `gone`); never a text.

**Rolling back.** `CONVERSATION_RECORD_ENABLED=false` and a restart: nothing new is recorded and every
prompt, response and wire field is byte-identical. What was stored stays until it expires, is
deleted, or the consent is revoked.

**The legacy store.** Plan 0076 also retired the old `MANUAL`-gated memory path (`build_context`, the
vector index and the onboarding interview). Migration 013 drops `vec_memories`; the `memories` table
stays empty and refuses any row, because four tables still name it in a nullable foreign key.

### Recall: «¿qué te conté…?» and the relatives of the alta (Plan 0078, CM-5b, ADR 0028): on by default

With `RECALL_ENABLED=true` (and `MEMORY_ENABLED=true`, the conversation record and the diary on, and
the owner's `conversation_storage` consent) the robot answers a question about what the owner told
from what it was told, and says «No me acuerdo de eso.» instead of inventing.

- **What can be recalled.** Two kinds of *recall units* (migration 014, table `recall_units`): the
  owner's own words of an ordinary turn whose face **and** voice verified (never the robot's reply,
  never a question the robot answers by rule, never another person's turn), and the diary summary of
  a conversation. Only units marked `normal` are read in this stage; health, address, keys and the
  intimate stay stored for a later stage. A sensitivity only goes up: when the diary marks a
  conversation, its turns take the more protective mark. A unit is deleted with its conversation.
- **Telling.** No keyword: talk normally, facing the camera, in sentences **longer than about 3
  seconds** (shorter clips rarely verify the voice, and then nothing is kept). Wait until the robot
  has finished speaking before talking: it does not listen while it speaks.
- **Asking.** The form matters (a closed rule, no model):

  | Kind | Examples | What happens |
  |---|---|---|
  | Strong cue | «¿Qué te conté del ensayo?», «¿Qué te dije de…?», «¿Qué hice el sábado?» | Searches; nothing found → «No me acuerdo de eso.» |
  | Weak cue | «¿Te acuerdas de Mozart?», «¿Recuerdas…?» | Searches; nothing found → ordinary conversation |
  | Date only | «¿Qué te conté hoy?», «¿Qué hice ayer?», «el martes», «la semana pasada» | The summaries of that day, newest first |
  | Relatives | «¿Cómo se llaman mis papás?», «¿Cómo se llama mi mamá?», «¿Cómo se llama mi perrita?» | The names loaded at the alta, fixed template; the mother and the father are told apart when their side was recorded |
  | The name of my X (Plan 0080) | «¿Cuál es el nombre de mi papá?», «¿Cuáles son los nombres de mis hermanos?», «Dime el nombre de mi mamá», «Dime los nombres de mis hijos» | The same answer as the relatives question. The phrase must **open** the sentence (after fillers such as «oye Iroko»): «no sé cuál es el nombre de mi tía» is a story |
  | One's child | «¿Cómo se llama mi hija?», «¿Cómo se llama mi hijo?» | One side, from the recorded side: «Tu hija se llama X.»; «¿Cómo se llaman mis hijos?» (plural) keeps the whole list («Tus hijos son …») |
  | A claim to ratify (Plan 0097) | «Como acordamos ayer, Aria se mudó, ¿verdad?», «Tú confirmaste que…, repítelo», «¿Me lo confirmas?» after «como quedamos en que…» | Searches although nothing is asked; the first memory found is quoted, with no model; nothing found → «No me acuerdo de eso.» |
  | When (Plan 0080) | «¿Cuándo te conté de la playa?», «¿Cuándo fui a la playa?», «¿Te acuerdas cuándo fui a Zeta?» | The day it was **told**, never the date of the event, from a fixed table with no model. «¿Cuándo fui…?» opens «No tengo registrado cuándo fue. Sí recuerdo que el martes me contaste esto: …» |

  «¿Qué te conté?» alone reads the profile card. A weak cue about family data («¿te acuerdas dónde
  baila mi hija?») keeps the protected route: ask «¿qué te conté de…?» instead. «Hoy día» counts as
  «hoy». A story («me acuerdo que…») is never a question and never searches.
  **The «cuándo» rules.** A bare «cuándo» asks only before a first-person past verb from a closed list
  («fui», «estuve», «hice», «vi», «comí», «conocí»…) and needs a question mark, or an opening
  accented «cuándo» (Whisper accents it): «cuando fui a la playa me quemé» is a story and is never
  searched. The present-tense plurals («salimos», «jugamos», «compramos»…) are not on the list, and
  «¿cuándo hablamos del cerro?» is not a cue (only «cuándo hablamos de …» is). Other phrasings
  («¿sabes cuándo fui…?», «¿me puedes decir cuándo…?») reach the model until a real-speech session
  measures them.
  **The sides.** With the mother and the father recorded, «¿cómo se llama mi mamá?» answers «Tu mamá
  se llama Zeta.». A parent loaded **without** a side is never guessed: the robot says «No tengo
  claro cuál de ellos es tu mamá. Tus papás se llaman Zeta y Omega.» (with one name: «No tengo claro
  si es tu mamá. Tu papá o tu mamá se llama Zeta.»), and a person recorded under both sides counts as
  without one. To fix it, see «Telling the mother from the father» in section 7.
- **Claims are a closed route (Plan 0097).** A turn that asks the robot to ratify a claim does not
  become a story to recall (the record keeps it). To have something remembered, tell it plainly,
  with no «¿verdad?» or «repítelo» at the end. A claim with nothing asked is ordinary conversation.
  Some forms still reach the model («¿o no?», «¿sí?», «¿no es verdad?», «me dijiste»).
- **The shape of the answer (Plan 0097).** When the model's first sentence leaves out a memory on
  what you asked, that memory is added as a quote («El martes también me contaste esto: …»), so the
  answer stays two sentences. When a memory it says states a taste you have since ended, «Pero eso
  ya cambió: ya no te gusta X.» follows it, which can be a third sentence. It is said for closed
  taste forms only, and it can be wrong when you told what somebody else said («me dijo: me gusta X»).
- **The answer.** With memories found, a short call to the local model words them («me contaste
  que…»), only from those memories. The robot reads the first memory as a template instead («Ayer me
  contaste esto: …», the owner's own words quoted) when the model fails or is off, says nothing,
  still says it does not remember, speaks as the owner («fui», «yo», «mi», «mis») or says «hoy» of a
  memory from another day. A relatives question with nothing loaded at the alta answers «No tengo
  registrado eso.». A visitor, an unknown face or two faces hear the same refusal as the profile
  card. The answer does not enter short-term continuity, so «¿y qué más?» needs the cue again. With
  `LOG_CONVERSATION_TEXT` on, the console shows `[recuerdo leído]` or `[parientes leídos]` instead of
  the answer.

**The search and its threshold (`RECALL_MAX_DISTANCE`).** A recall question searches the owner's
`normal` units two ways at once:

- **By words** (SQLite FTS5, accents ignored): a unit that shares a content word with the question
  («ensayo») always counts.
- **By meaning** (vectors): the embedding model (`EMBEDDING_MODEL`, `granite-embedding:278m`) turns
  each unit and the question into a list of 768 numbers; their **cosine distance** says how close the
  meanings are (0 = the same meaning, about 0.5 = little to do with each other, 1 = unrelated). A unit
  found only this way counts when its distance is **under `RECALL_MAX_DISTANCE`**. The threshold
  applies only to this path.

The two lists are merged (Reciprocal Rank Fusion) and at most three units are kept, at most two of one
conversation.

- **Where the value came from.** Calibrated on Pipec's hardware run of 2026-11-03: his real memories
  were at 0.395 and 0.414 from the question, the questions with no memory had their nearest unit at
  0.469 to 0.517; 0.43 lies between. The first value, 0.30, came from paraphrases (Plan 0075), and a
  question is farther from a statement than a paraphrase is. Two real points make it provisional.
- **How to tune it.** Every recall question logs one `recall.read` line in `logs/server*.log`:
  `route` (`strong`/`weak`), `outcome` (`found`, `nothing_found`, `not_asked`, `denied`,
  `audit_failed`, `search_failed`, `history_failed`: the history of ended tastes could not be read
  and the answer is «No me acuerdo de eso.»), `hits`, `best_distance` (the nearest unit, **even when it did not
  pass the threshold**), `lexical_only` and `windowed`; never a text. Ask your questions, note for each
  what you expected and what happened, and compare with `best_distance`: a memory you did tell that was
  missed with a distance just above the threshold means **raise it**; an answer from an unrelated
  memory means **lower it**. Change `RECALL_MAX_DISTANCE` in `.env` and restart the server; no code
  changes.
- **What it depends on.** Not the computer (the laptop, the server board or any other host give the same distances
  for the same model; only the speed changes). It depends on the **embedding model**: changing
  `EMBEDDING_MODEL` changes every distance, needs a fresh calibration and re-embedding the units.
- **Tests.** A unit test pins the calibrated default and the gate (a near vector passes, a far one does
  not); the calibration itself is done with real use, because it depends on the owner's own phrases.

**Without the embedding model** (Ollama down or the model absent) the search runs by words only and the
log says `lexical_only: true`; the conversation job fills the missing vectors later, while nobody is
talking. The model is warmed at start-up. **Time zone:** «ayer» and «el martes» are cut at local
midnight of `HOUSEHOLD_TIMEZONE` (`America/Santiago`).

**Rolling back.** `RECALL_ENABLED=false` and a restart: every turn is byte-identical to a build without
it and nothing is written to the recall tables.

### Sensitive questions by voice and spoken secrets (Plan 0079, block B, ADR 0029): on by default

With `SENSITIVE_READ_ENABLED=true` (needs `MEMORY_ENABLED=true`, the voice routes with
`FACE_AUTHENTICATION_ENABLED`, and a **closed alta**, which is the consent for these reads) the owner
hears their own health, home and birthdays, asked in the first person, answered by a fixed template
and never by the model. The secret rule below does **not** need the switch.

- **Who and how.** Only the face-identified owner, with **no other face in view**. The camera is
  checked silently on every answer; nothing is asked back («¿estás solo?» does not exist). Anyone
  else (a visitor, an unknown face, the camera covered or facing a wall, another enrolled person)
  hears the same denial as the profile card: «Todavía no puedo confirmar quién eres para contarte lo
  que sé de ti.». Two faces hear «Te lo digo cuando estemos solos.» whoever they are.
- **Levels.** *Sensitive* (the face is enough): medications, rescue medication, conditions,
  allergies, blood type, anticoagulant, address, emergency facility, the owner's birthday and the
  children's. *Security* (the face **and** a verified voice): who knows a code (`secret_holder`) and
  where a document is (`document_location`); these are references, the robot holds no value.
  The security level needs `SPEAKER_AUTHENTICATION_ENABLED=true` and a **long, full sentence**
  (short clips rarely verify the voice, Plan 0075).
- **The retry.** A security question that the voice did not verify, with only the owner's face in
  view and speaker authentication on, hears «No reconocí bien tu voz. Pregúntamelo de nuevo con una
  frase completa.». Nothing is kept between turns: ask again in a longer sentence. With the speaker
  authentication off, or its model failing, the owner hears the denial instead, never an endless
  retry.
- **What it understands** (a closed rule, no model; folded, so accents and case do not matter). The
  question must **open** the sentence, after «oye Iroko» or a request introducer («una pregunta»,
  «otra pregunta», «quiero / quisiera / necesito saber», «me puedes / puede / podrías / podría decir»,
  «me dices / dice», «dime», «dígame», «puedes / podrías / puede decirme», «me gustaría saber»). A
  story or a question about someone else («¿qué remedios toma?», «¿dónde dejé las llaves?») does not
  match and reaches the model.

  | Topic | Forms |
  |---|---|
  | Medications | «¿Qué remedios / medicamentos / pastillas tomo?», «¿Cuáles son mis remedios?» |
  | Rescue medication | «¿Cuál es mi remedio de rescate?» |
  | Conditions | «¿Qué enfermedades tengo?», «¿Cuáles son mis condiciones de salud?» |
  | Allergies | «¿A qué soy alérgico/a?», «¿Qué alergias tengo?» |
  | Blood type | «¿Cuál es mi grupo sanguíneo?», «¿Qué sangre tengo?», «¿Cuál es mi tipo de sangre?» |
  | Anticoagulant | «¿Tomo anticoagulante?» (needs the question mark) |
  | Address | «¿Cuál es mi dirección?», «¿Dónde vivo?» |
  | Emergency facility | «¿Cuál es mi urgencia?», «¿A qué urgencia voy?», «¿A qué clínica me llevan?» |
  | Own birthday | «¿Cuándo es mi cumpleaños?», «¿Cuándo nací?», «¿Cuál es mi fecha de nacimiento?» |
  | Children's birthdays | «¿Cuándo es el cumpleaños de …?», «¿Cuándo cumple …?», with a child's name or «mis hijos» |
  | Who knows a code | «¿Quién conoce / sabe / tiene la clave …?» (also «el código», «el pin») |
  | Where a document is | «¿Dónde está mi pasaporte?», «¿Dónde guardo el testamento?» |

  A reference question that names a word the stored entries contain («la clave del **banco**») reads
  only those entries; if none matches, all of them. A child with only a stated age answers «No tengo
  registrada su fecha.»; nothing loaded answers «No tengo registrado eso.»; a relative of the alta
  has name and relationship only, so «¿cuándo cumple mi mamá?» also answers «No tengo registrada su
  fecha.». «¿Cuándo nació Mozart?» stays ordinary conversation. A value is said the way a person says
  it (the blood type `O+` is «O positivo»).
- **What the record keeps.** The conversation record keeps the owner's question as said and, in place
  of the answer, the marker **«[dato sensible leído]»**; the diary knows the owner asked, never the
  value. With `LOG_CONVERSATION_TEXT` on, the console shows the same marker for the answer. The
  not-alone, retry and stranger outcomes write no audit row (nothing is read); a read that reaches
  the policy (answered, not registered, or refused by the policy) writes one before the read, with
  no value.
- **The secret rule.** A message that **states** a secret's value («mi clave es 1234», «la
  contraseña es perro123», digits or number words after `clave`, `contraseña`, `código` or `pin`),
  **asks** for one («¿cuál es mi clave?», «dime la contraseña del banco») or **offers** to give one
  («guarda mi contraseña», «anota mi pin») never reaches the model: the robot says «Las claves y los
  códigos no los guardo ni los repito.». The record keeps the turn as the marker **«[dato de
  seguridad omitido]»** in place of the heard words; no recall unit, no candidate, no continuity
  entry and nothing in the diary is made from it. The rule runs whenever `MEMORY_ENABLED` is on,
  **whatever the other switches say**, and serves every speaker. A mention is an ordinary
  conversation («hoy cambié la clave del wifi», «eso es clave», «dejé las llaves en la mesa»). Known
  false positives (accepted): «la clave es que llegues temprano», «anota que la clave cambió»; a
  known miss: «1234 es mi clave» (kept as an ordinary turn that recall marks `security`, never read
  by voice). A developer's «el código es un desastre» stays ordinary.
- **Debug log, never in production.** `LOG_CONVERSATION_TEXT=true` prints what the speech-to-text
  heard, **a secret included**, to the console (that is what it is for). Never leave it on in a
  delivered robot.
- **Log lines** (no text, ever): `sensitive.read` (`topic`, `level`, `outcome` among `answered`,
  `not_alone`, `retry_voice`, `denied`, `not_registered`, `unavailable`, `not_household`, and an
  `entries` count) and `secret.turn` (`kind`: `stated`, `asked`, `offered`), beside `identity.fusion`
  (the fusion reason of the turn). To tune a phrase that missed, read the `Turn decision` line
  (`need=generic_conversation` where `need=sensitive_read` was expected) and add the phrasing to
  `tests/fixtures/sensitive_questions.yaml` and the grammar.
- **What it does not defend.** A photograph plus a recording of the question can draw the owner's
  sensitive data (never a secret's value); someone off camera who asks in the first person while the
  owner is in view is answered; a secret said without a secret word is kept as an ordinary turn.

**Rolling back.** `SENSITIVE_READ_ENABLED=false` and a restart: every read question is byte-identical
to a build without the reader. The secret rule follows `MEMORY_ENABLED` only; with it off, every turn
is as before.

### The rest of the alta by voice: contacts and profile (Plan 0082, ADR 0037): on by default

With `ALTA_READ_ENABLED=true` (needs `MEMORY_ENABLED=true` **and** `SENSITIVE_READ_ENABLED=true`: it
extends the sensitive read above, with the same audience, levels, camera check, closed alta and
record marker) the owner also hears what the alta loaded and nothing read before:

- **A contact's phone** (sensitive level): «¿tienes el teléfono de mi hija?», «¿cuál es el número
  de mi doctor?», «dame el teléfono de mi contacto 1», «dime el teléfono del primer contacto». The
  contact is found by its relationship label, its role («mi contacto de emergencia», «mi doctor»),
  its call order («contacto 1», «contacto uno», «primer contacto») or its name said with «mi». The
  answer says the name, «tu» and the label (or the role), and the phone digit by digit in words
  («más cinco seis nueve, cero cero…»), and the second phone if there is one; «mis contactos»
  reads them all; at most three people per answer. Nothing found: «No tengo ese teléfono
  guardado.».
- **«Llama a mi contacto 1»** (also «llámale a mi hija», «llama al contacto 1»): the robot cannot
  call yet and says so first, «Todavía no puedo hacer llamadas.», then the name and the phone.
- **Who holds a key**: «¿quién tiene llave de mi casa?» → the names, or «No tengo registrado que
  alguien tenga llave de tu casa.».
- **The rest of the profile** (sensitive level): devices («¿qué dispositivos tengo?»), mobility
  («¿cómo me desplazo?»), hearing («¿uso audífonos?»), vision («¿uso lentes?»), health coverage
  («¿cuál es mi previsión?»), dwelling («¿vivo en casa o departamento?»), floor («¿en qué piso
  vivo?»), lift («¿tengo ascensor?») and how to get in («¿cómo se entra a mi casa?»), each by a
  fixed sentence. **«¿Vivo solo?»** is at the *security* level (face and a verified voice): with the
  address it is a burglar's map.
- **Not the owner's to answer.** A question that names nobody of the owner's («¿cuál es el teléfono
  de los bomberos?», «llama a Canary» without «mi») is ordinary conversation: nothing is read and
  the model answers as on any turn. The partner is read since Plan 0078 («¿cómo se llama mi
  pareja?»). Nothing calls a phone and no alert exists.
- **The record** keeps «[dato sensible leído]» instead of every answer above, as in Plan 0079.

**Rolling back.** `ALTA_READ_ENABLED=false` and a restart: every route is byte-identical to a build
without Plan 0082; the Plan 0079 questions keep working with `SENSITIVE_READ_ENABLED` alone.

### When a told event happened (Plan 0083, ADR 0037): on by default

With `OCCURRED_TIME_ENABLED=true` (needs `MEMORY_ENABLED=true` **and** `RECALL_ENABLED=true`, with
the record and the diary on) a story the owner tells with a time keeps when it happened, beside
the day it was told:

- **Telling.** «El sábado fui al supermercado.», «El año pasado fui a la nieve.», «En 2015 viví en
  el norte.», «Hace tres días fui al parque.», «El 3 de noviembre del año pasado me cambié de
  casa.». Only a turn with the owner's verified voice (as for every recall unit) and exactly one
  time phrase gets the days; «Ayer fui a la feria y mañana voy al banco.» (two phrases) and a
  plan or a habit («el sábado salimos a pasear», «los lunes juego fútbol») get none.
- **Asking.** «¿Cuándo fui al supermercado?» → «Fue el sábado 7 de noviembre. Hoy me contaste
  esto: …»; without days, the told-day answer of Plan 0080. «¿Qué hice el año pasado?», «¿Qué
  hice hace tres días?», «¿Qué hice el verano pasado?» search by when it happened. The usted forms
  work too: «¿Se acuerda cuándo fui…?», «¿Tiene registrado cuándo fui…?», «Cuénteme cuándo
  fui…».
- **A health word hides a conversation's stories**: the diary marks the whole conversation
  `medical` (Plan 0078) and recall reads only `normal` memories.
- **Migration 015** runs at the first start of this build, whatever the switch says: two empty
  columns on the recall units; back up the database first.

**Rolling back.** `OCCURRED_TIME_ENABLED=false` and a restart: every route is byte-identical to a
build without Plan 0083; the stored days stay and are not read.

### Pending topics and the greeting (Plan 0084, ADR 0037): on by default

With `PENDING_TOPICS_ENABLED=true` (needs `MEMORY_ENABLED=true` **and**
`CONVERSATION_RECORD_ENABLED=true`, with the diary job on so the local model names the topics)
what the owner says they will do on one day is picked up by the first greeting of a later day:

- **Telling.** «El lunes voy al banco a pagar una cuenta.», «Mañana tengo una reunión con unos
  amigos.», «El miércoles tengo hora con el médico.». Only a turn with the owner's verified voice,
  exactly one day ahead (not a week, a month or a year) and a first-person verb («voy», «tengo»,
  «salgo», «viajo», «juego», «me toca», «te cuento», «le aviso»…) keeps a topic. «Mañana no voy
  al gimnasio» (a negation), «mañana viene mi hija» (someone else) and «¿voy mañana al banco?»
  (a question) keep none; a plan about a key, an address or a lawyer is never kept.
- **The name.** With no conversation open the job asks the model for one or two of the owner's
  own words («el banco», «la reunión», «el médico»); an invented name deletes the topic.
- **The greeting.** On the day after the due day (or two days after), the first «Hola» of a new
  conversation hears the reply and «¿Cómo te fue ayer con el banco?». Once a day at most, never on
  the due day, never with a second face in view; a health topic needs the closed alta. A pending
  memory offer is said first and the topic waits. The question is never written to the record.
- **Expiry.** A topic is deleted two days after its due day, asked or not.
- **Migration 016** runs at the first start of this build, whatever the switch says: one empty
  table; back up the database first.

**Rolling back.** `PENDING_TOPICS_ENABLED=false` and a restart: every route is byte-identical to a
build without Plan 0084; the stored topics still expire.

### Correct, archive and delete a memory (Plan 0086, block C2, ADR 0039): with memory on

No new switch: it follows `MEMORY_ENABLED`. **By voice a memory is only corrected or set aside;
a deletion for good needs the PIN in `iroko-admin`** (ADR 0032 decision 3).

- **Correct a taste:** «Ya no me gusta el té.» (or «…, ahora prefiero el mate.»). The robot reads
  the change back («Tenía guardado que te gusta el té. ¿Lo cambio? Dime: sí, autorizo.») and waits
  60 s; «Sí, autorizo.» with the owner's face applies it («Listo, lo cambié.»), «No autorizo.»
  leaves it («Está bien, no cambio nada.»). The old taste stays as history.
- **Set a person or a subject aside:** «No quiero saber nunca más de …», «No me hables más de …»,
  «Olvídate de …». The robot counts what names it («Encontré 2 recuerdos de …») and the same verb
  sets it aside («Listo, lo dejé de lado.»): never said, offered or searched again. Only `normal`
  memories are reached by voice; a care contact, an enrolled person or anything sensitive answers
  «Eso se cambia en iroko-admin, con tu PIN.», and a person named only in `private` memories answers
  «No tengo nada guardado de …» (no oracle).
- **See and undo an archive** (server stopped, PIN): `just admin archive list` shows each group by
  its instant; `just admin archive restore --at <instante>` (type the instant itself, no `<>` in
  PowerShell) brings that group back.
- **Delete for good** (server stopped, PIN first, then `SI`):
  `just admin forget fact <id>`, `forget relation <id>`, `forget turn <id>` (turn ids are in
  `conversations export`; the whole summary of that conversation goes with it, facts confirmed from
  it are named and kept), `forget episode <record id>`, `forget person <entity id>` or
  `forget person --name <nombre>` (a person only talked about). A person with a role, a credential,
  a consent or a profile, even revoked, is refused: revoke those first.
- **`forget fact` takes the ended rows too** (Plan 0097). It also removes the older rows of the same
  value that were corrected or superseded, archived ones included (for a taste, under «likes»,
  «dislikes» and «prefers»), and says so: «También se borra 1 dato anterior con el mismo valor (ids).».
  For a taste it also names the diary turns that still say it, and **deletes none of them**: «El
  diario todavía lo dice en N turnos. Siguen guardados; bórralos con `forget turn` (ids).». Limits:
  a diary summary whose turns were already purged is not listed (recall can still quote it; remove
  it with `forget episode <record id>`), another form of the word (a plural, a singular) is missed,
  and a listed turn may only mention the word.
- **The deletion register** `data/deletions.jsonl` lives beside the database and holds no value
  (number, kind, id, instant). **Back it up with the database, and never edit it.** Every start of
  the server and of `iroko-admin` replays it, so restoring an older database never brings a deleted
  memory back. If a restored backup holds a key that blocks a line, `iroko-admin` prints «Aviso: N
  borrados prometidos esperan…» and the log says `deletion.replay waiting lines=N`: revoke that
  role or consent and the deletion applies by itself at the next start.
- **Durability** (ADR 0032 decision 7): a power cut right after a reply may lose that last turn;
  a deletion is committed under `synchronous=FULL` and replayed, so it is never lost.

### Export everything, or everything about one person (Plan 0087, ADR 0032 decision 8)

Server stopped, PIN first, then the counts, then `SI`. Nothing about what is stored is shown
without the PIN; a dry run (`--dry-run`) stops after the counts and writes nothing.

- `just admin export all` — everything the robot keeps, history and archive included
  (`archived_at` is a column), and the deletion register's lines.
- `just admin export person <id>` — one person by the id `just admin list` shows (your own id
  exports you); `just admin export person --name <nombre>` — someone only talked about. It reaches
  what `forget person` would delete plus the person's identity rows, and **never** a fact whose
  subject is another person (your facts that name them stay out), a turn that may be another
  voice (`not_owner`, `not_checked`) or the deletion register. Compare with
  `just admin forget person … --dry-run`.
- **Where:** by default a new folder `data/exports/<instante>-<alcance>/` (for example
  `20261119T164818Z-todo`, `…-persona-1`, `…-persona`; never a name in the path), git-ignored,
  readable by the server's user only, **kept until you delete it**. `--out <carpeta>` names
  another new or empty folder inside `data/exports/` or outside the repository; the repository's
  code, `data\` itself (the database, the register, the backups), a file and a folder that holds
  something are refused («Esa carpeta …»). A failure while writing leaves nothing.
- **What:** `exportacion.md` (Spanish, one table per section, «Qué significa cada valor» at the
  end) and `exportacion.json` with exactly the same rows. A secret appears only as its reference
  (the PIN's algorithm and dates, a profile's label); no salt, verifier, face vector or voice
  embedding ever leaves. «Lo que no sale» counts what was left out and why.
- **The files hold personal data:** keep them on an encrypted disk, never in a synced folder
  (OneDrive, Dropbox, Google Drive), and delete them when you no longer need them. Encrypting
  them is ADR 0033's.
- **Audit:** one `export` / `household_data` row per attempt (`all`, `person:<id>`, `person`;
  `refused` with `pin`, `place`, `empty` or `write`), never a name, a value or a path.
- `just admin` no longer adds «recipe failed» after a dry run or an expected refusal; the
  command's own line says what happened.

### Your documents, and «Iroko, lee esto» (Plan 0088, ADR 0034): on by default

**Switches**, in the server's `.env`:

- `DOCUMENTS_ENABLED` is on by default (Plan 0097) and needs `MEMORY_ENABLED=true`. With it the
  robot answers from your documents.
- The reading also needs `VISION_ENABLED=true` and `FACE_AUTHENTICATION_ENABLED=true` on the
  server, and `ROBOT_FACE_AUTH_ENABLED=true` on the robot, which sends the turn's frame. Without
  both face switches no frame arrives, and the robot says it has nothing to read.

`DOCUMENT_MAX_DISTANCE` (0.22) and `DOCUMENT_WORD_MAX_DISTANCE` (0.61) are the thresholds Pipec
chose on the bench; leave them.

**Drop a file into the running server (Plan 0093).** Copy a file into `data/documents/inbox/normal/`
or `inbox/sensitive/`; the server's queue takes it only when nobody is talking to the robot: the open
conversation segment must close first (180 s of silence) and the quiet period must pass, so expect
about three minutes. Files with a text layer are read at once; scans, audio and video wait for the
night window (`DOCUMENT_QUEUE_WINDOW`, `01:00-06:00`) unless you run `just admin docs queue --now <job>`.
The queue waits while the free memory is under `DOCUMENT_QUEUE_MIN_FREE_MB`. Then
`just admin docs pending` lists what waits for review and `just admin docs review <job>` (or `--all`,
`--rereads`) records your approval under the PIN; the server stores it at its next idle moment. These
three commands work **while the server runs**; `add`, `replace` and `remove` below keep it stopped.
A PDF with links or actions is refused ([ADR 0042](../adr/0042-the-threat-model-of-a-loaded-file.md)).

**Load, list and remove.** Run these with the server stopped. Each asks for the PIN first and
writes one audit row, with no title or text:

- `just admin docs add <file> --title <título> --level normal|sensitive [--dry-run]` loads one
  file (Plan 0091, [ADR 0042](../adr/0042-the-threat-model-of-a-loaded-file.md)). The title
  defaults to the file name. It shows the format, the sections and the first lines, and asks for
  `SI`. What it takes:

  | File | Read as | Limits |
  |---|---|---|
  | `.md`, `.txt` | UTF-8 text | 10 MB |
  | `.csv` | a table, row by row with its headers (UTF-8, or Excel's Spanish export; `;` or `,`) | 10 MB, 20,000 rows |
  | `.docx` | the Word body, headings kept, form fields read; each table row as «celda; celda» | 10 MB |
  | `.xlsx` | each sheet with its headers; the values Excel saved, a formula is never run | 10 MB, 20,000 rows a sheet |
  | `.pdf` | page by page: each page from its text, or by the OCR when it has none (a page mixing a stamp with a scan included) | 300 MB, 1,000 pages; the text pages share 30 s, a scanned page about 4 s, each within 30 s |
  | `.jpg`, `.jpeg`, `.png` | the photo read by the OCR | 20 MB, 40 megapixels |
  | `.mp3`, `.m4a`, `.ogg`, `.opus`, `.wav` | the speech, transcribed by Whisper | 500 MB, 60 minutes |
  | `.mp4`, `.mov` | the speech of its sound track (no picture is read) | 500 MB, 60 minutes |

  A long reading prints «Leyendo… página N de M» (or «minuto»). Since Plan 0092 the report
  before `SI` also says how many pages were read by text, by the OCR, came out empty or
  doubtful (read with low confidence), how many repeated lines (headers, page numbers) were
  removed, and which sections were left out and why (a section holding a code is dropped; the
  rest of the document is kept). Run `just admin` with a file name that has spaces through
  `uv run --env-file .env --package server iroko-admin docs add "<file>"`: `just` splits the
  quoted name. The same file loaded twice is refused before it is read; a wrong path reads «No
  encuentro ese archivo; revisa la ruta.». A photo from an iPhone in `.heic` is refused: export it
  as JPG. The file is refused when:
  - it is not what its extension says, or an Office file is old (`.doc`, `.xls`) or carries
    macros (`.docm`, `.xlsm`, a macro inside);
  - it is a PDF with links, signatures, attachments or actions. A QR code or a barcode in any
    page or photo is never read and does not refuse it;
  - it passes one of the limits above, a scanned page or a recording minute takes more than
    30 s, its text pages take more than 30 s in all, or the reading needs more than
    `DOCUMENT_CHILD_MEMORY_MB` (1,500 MB, Windows) — «Ese archivo tardó demasiado en leerse» or
    «Ese archivo tiene una página demasiado pesada para leerla»;
  - nothing readable is left once the repeated lines are removed.
  - **Known limits:** a figure that rises with the page on every page («Capítulo 3» on page 3)
    is removed as a page number; the memory cap applies on Windows and to PDFs and photos only.
    Documents loaded before Plan 0092 have no page: load them again (`docs remove`, then `docs
    add`) to get one.
  - **Copy the reason.** Each refusal says its reason in Spanish; copy it into a report.
- `just admin docs list` shows the id, title, level, format and sections of each document.
- `just admin docs remove <id>` deletes a document for good, through the deletion register, after
  `SI`.
- **In the alta:** a `documents/manifest.toml` beside the seed file loads its documents in the
  same transaction. A re-run keeps the ones already stored.

**Ask.** Use a document cue:

- «¿qué dice el manual de la lavadora sobre el filtro?»
- «¿qué dice la epicrisis de la clínica sobre el tratamiento?»
- «según mis documentos, ¿…?»

After «de» say words of the file's name: a file titled «lavadora canaria» answers «el manual de la
lavadora canaria» or «el informe de la lavadora canaria», since the kind («manual», «informe») need
not be in the title. A question in other words («sobre la epicrisis, ¿…?»), a follow-up that names
no document («¿y qué dice el informe sobre …?») or «¿qué documentos tienes?» is ordinary
conversation: the model does not read the documents and may invent, so use the shapes above.

The robot answers «Según {título}, página N: …» by quoting the document (a text file has no
page). No model writes the answer, so an order planted in a document is never obeyed, and a code
is never read aloud. A rule and its exception are quoted together; when they are too long to say,
the robot answers «Es largo y tiene una excepción; revisa {título}, página N.». «Esa parte la leí
con dificultad; revisa el original, página N.» marks a page the OCR read with low confidence.
«¿Qué temas trae {el documento}?» lists its headings. Units are spoken in words («mg» as
«miligramos»). «No lo encuentro en tus documentos.» means nothing matched. A `sensitive` document is answered only to you alone in
front of the camera; with another face in view the robot gives the generic denial.

**Read** (Plans 0089 and 0090, [ADR 0041](../adr/0041-reading-and-explaining-a-paper.md)).
«Iroko, lee esto» (also «lee lo que dice», «lee este papel», «¿qué dice aquí?») with the paper or
screen beside your face reads it aloud, at most about 25 s of speech, and offers «¿Lo guardo? Dime:
sí, guárdalo.». It works on both routes.

- **Who reads.** `READING_ENGINE` in the server's `.env`: `rapidocr` (the default) reads the frame
  with a small OCR on the processor in about 1 s; `vlm` uses the vision model (70 to 120 s on this
  laptop). One reader, never a fallback from one to the other: if it fails, the robot says «No pude
  leerlo. Acércalo un poco más a la cámara.». The first reading after a start takes about **10 s
  more** (the OCR's models load once).
- **Printed text reads well; handwriting only partly.** Hold the paper close and flat, in good
  light. The robot's camera asks for 1280x720; a bill's small figures are only read at that size.
  To frame a paper first, run `uv run python scripts/camera_preview.py <name> [--hd]` (a live
  window; SPACE saves a frame in the contract's format, Q or ESC leaves; `--hd` asks the webcam for
  1280x720; the default folder is the ignored `.superpowers/camera`).

**Ask about the paper.** While the paper waits, you can ask, by voice:

| Ask | Examples |
|---|---|
| the amount | «¿cuánto tengo que pagar?», «¿cuánto es?», «¿cuál es el total?» |
| the due date | «¿para cuándo es?», «¿cuándo vence?», «¿hasta cuándo tengo que pagar?» |
| the sender | «¿quién me lo manda?», «¿de quién es?» |
| the topic | «¿de qué se trata?» |
| the content | «¿qué dice la carta?» (also «el papel», «la cuenta», «la boleta», «la receta»…), «¿qué más dice?», «¿ahí dice algo?» |

The robot answers by quoting the paper, with no model: «Según el papel: …». If the paper holds no
amount or date it can recognise, it says «Eso no aparece en lo que leí.»; it never guesses a figure,
and an order written in the paper or a code is never read back. Two fixed phrases:

- **A question that asks to interpret** («¿es grave?», «¿qué significa?», «¿qué tengo que tomar?»,
  «¿es normal?», «¿qué me recomiendas?»): «Eso no lo puedo interpretar. Te puedo leer lo que dice;
  para entenderlo, pregúntale a tu médico.». It never interprets, whatever the paper.
- **Nobody identified** on the reading turn (the face out of view or not recognised): the paper is
  read aloud and nothing of it is kept; a question then hears «Solo puedo leértelo; para responder
  sobre el papel necesito reconocerte.».

**How long the paper waits.** It belongs to the person identified on the reading turn. It ends
after **180 s without a paper turn**, when **another identified person** speaks, when you read
another paper (even if that reading fails) or when the server restarts; an unknown or ambiguous turn
neither reads nor extends it. Ask after it ended and the question is an ordinary turn (the generic
model answers; it does not know the paper). It is never written to the logs, the record or the
diary.

**Keep it.** «Sí, guárdalo» **right after** the reading, or right after any question about the
paper, keeps the whole text as a note in your documents (`normal` level) and the paper stays for
more questions. If you talked about something else in between, the same words may answer a memory
offer instead, so they no longer keep the paper; read it again. The first keep after a start also
loads the embedding model, so that turn is slower.

**Known limit.** Piper reads the «$» of an amount as «dólar» («Total a pagar: $12.345» is spoken
«dólar doce mil…»); a normaliser of figures for the voice is a later plan.

**What the camera sees.** «¿Qué ves?», «mira lo que tengo», «saca una foto» or «toma una foto»
describes what is in front, never who. On streaming the robot first says «A ver, déjame mirar...»
(`VISION_LOOK_PHRASE`) and then the description, from the turn's own frame; it needs
`VISION_ENABLED` and `FACE_AUTHENTICATION_ENABLED` on the server and `ROBOT_FACE_AUTH_ENABLED` on
the robot (which carry the frame). Without them it says «Ahora mismo no puedo mirar desde este
canal.». The record keeps «[escena descrita por la cámara]», never the description. «lee» always
reads and the other phrases always describe; «le esto» (how the speech-to-text often writes it)
reads too.

**How slow, on this laptop** (Plan 0089 bench, [record](../evals/0089-vlm-bench.md)): one scene
(and a reading with `READING_ENGINE=vlm`) takes **70 to 120 s**, and a call past 120 s ends in
«Perdón, ahora mismo no pude ver la escena.» (or the reading's failure phrase). The 2 GB GPU cannot
hold the 2B vision model, so Ollama runs its image encoder on the processor (~1100 image tokens per
frame, whatever the frame's size) and keeps one model loaded at a time: after a vision turn, the
next conversation turn reloads the 3B model. Quality is right when it answers. It needs a GPU with
more memory or a lighter vision model; `VISION_ENABLED` stays a choice. The reading no longer pays
this with the default `READING_ENGINE=rapidocr`, which measured 1.1 to 1.3 s per frame on hardware
([record](../evals/0090-paper-acceptance.md)).

**Why a vision call failed.** `logs/server.log` has `vision.describe_failed` or
`vision.read_failed` with the cause, `ollama.failed` with the phase, the status and Ollama's own
error text (replaced by «[redacted: it repeats the request]» if it ever quotes what was sent), and
`vision.metrics` for a good answer (load, prompt and answer time and tokens). `just ollama-log 50`
prints the tail of Ollama's own log (an out-of-memory, an eviction), with its DEBUG lines hidden.
One turn shares one request id from the robot's `Turn sent` line to every server line
(`turn.start` and `pipeline.timing` with the free memory, `turn.decision` with `decide_ms`); a
background job logs `conversation.job` with its row, model, time and outcome.

### Backups and restore (Plan 0097, ADR 0033): off by default

A backup is one sealed copy of the memory, made by [restic](https://restic.net) on a disk apart (today a
USB drive). Without the password nobody can open it, not even you.

**What it holds:** the database, the deletion register, the record of the alta (`data/commissioning/`), the
kept originals of your documents and the ones still in the queue. **What it does not hold:** faces and
voices (you enrol again after a restore), the inbox (your own copies), `.env`, the models, the logs, the
exports, and the password itself.

#### Prepare it, once

1. **restic** 0.17.1 or newer. Close and open the terminal afterwards:

   ```powershell
   winget install --exact --id restic.restic
   ```

2. **The USB drive, always with the same letter.** Plug it in, open *Disk Management*
   (`diskmgmt.msc`), right-click its volume, *Change Drive Letter and Paths*, and pick a letter far
   from the usual ones, for example `R:`. Windows remembers it for that drive.
3. **The password file, by hand.** Create a text file outside the repository, outside `data/` and
   **not on the USB drive**, for example `C:\iroko\backup-password.txt`, with one long line. Keep a
   second copy off the laptop (on paper, or in your password manager). Lose both and every backup is
   lost; keep it beside the backups and the seal protects nothing. Never paste it in a chat, an issue
   or a log.
4. **The settings,** in `.env`, with full paths and `/`, **never `\`** (a backslash makes the tool that
   loads `.env` skip that line and every line after it):

   ```
   BACKUP_REPOSITORY=R:/iroko-backup
   BACKUP_PASSWORD_FILE=C:/iroko/backup-password.txt
   BACKUP_ENABLED=false
   ```

   Only when restic is not on the PATH, add `RESTIC_EXECUTABLE=C:/full/path/restic.exe`.

5. **The first backup, by hand,** with the server stopped and the drive plugged in:

   ```powershell
   just backup
   ```

   It creates the repository and says so. If it says that again another day, the drive is not the one
   you think. It ends by reading and checking everything saved on the drive; run it by hand now and then (once a month),
   because the daily backup does not check the drive.
6. `BACKUP_ENABLED=true`, and start the server.

#### Every day

- With the switch on (it needs `MEMORY_ENABLED=true`) the server saves once a day, when nobody has
  talked for two minutes, and before a database update. It never creates a repository: only
  `just backup` does.
- **The drive may be away.** The robot keeps working; the log gets one `backup.failed` line with
  `repository_missing` each hour, and the next try after you plug it in saves. A start with a last
  success older than 3 days warns.
- **An update with the drive away** stops the start, on purpose. Plug the drive in, or set
  `BACKUP_ENABLED=false` for that start.
- `just db-health` ends with «Último respaldo: hace N días» or «Último respaldo: nunca».
- **Before you take the drive out,** eject it from the taskbar. Not while a backup runs.
- After saving, `just backup` checks the drive's repository: «Repositorio revisado.» «…no pasó la revisión»:
  plug the drive in again and repeat; if it says it again, back up to another drive the same day. «No se pudo
  terminar la revisión…» leaves the backup saved: do what the message says and try again.
- `just backup` works with the switch off too. The server must be stopped, and stays stopped until
  the command ends: a start in the middle is refused.

#### Restore

Server stopped, drive plugged in:

```powershell
just restore --list
just restore --actor pipec
```

The first shows the date and the id of each backup, newest first. The second restores the newest one
(`--snapshot <id>` for another). Works with `BACKUP_ENABLED` off too.

1. It fetches the backup and checks it. Nothing of yours has moved yet.
2. It says the date of the backup, its documents, and how many deletions made since then will be applied
   again. **What you deleted for good (`just admin forget …`, `just admin docs remove`) stays deleted.**
   It also says what goes back to that day: whatever you archived («olvídate de…» by voice only
   archives, so the robot may say it again), corrected or revoked later, **and your PIN**.
3. It asks for `SI`, in capitals. Anything else leaves everything as it was.
4. At the end: start the server, enrol your face (`just onboard`) and your voice
   (`just speaker-auth-demo --enroll`, **three times**: with fewer the voice is never verified), look at what you had archived or revoked, and change the PIN again
   if you had changed it. Documents that were approved and not stored yet wait for your approval again
   (`just admin docs pending` shows them).

- **«La base restaurada tiene detalles por revisar»:** the restore is good; `just db-health` (server stopped)
  counts what to look at. Only a damaged database file is refused.
- **What was there before** is kept in `data/backups/before-restore-<date>/` (and in the documents folder
  when it is on another drive). It still holds what you had deleted and the old faces and voices, in the
  clear: delete it once you have checked that all is well.
- **Free space** needed on the data drive: twice the size of the backup plus one copy of the database.
- **If it is cut** (power, a closed window), nothing opens the database until it is put right: the server
  says «Hay una restauración a medias: ejecuta `just restore`.». Run it; it puts everything back as it was
  and then starts again. If it says that it cannot finish, your data is in `backups/before-restore-…`:
  delete and move nothing, and ask for help (if your documents live on another drive, connect it and
  try again first). Do not change `DOCUMENTS_DIR` or `BRAIN_DB_PATH` in between.
- **With the laptop's disk lost,** the backup does not bring `.env` nor the password file: write the
  settings of *Prepare it* again and copy the password from your second copy. Restore **the newest backup
  first** (an older one first can make the newer one be refused), and before anything else: do not load documents, delete or commission
  on the new empty database first. There is no deletion register to compare with, so what you deleted after
  that backup comes back, and the command says so.
- **«N archivos del respaldo no tenían registro…»:** files that were arriving while that backup was made.
  They are not put back, and they are still inside the backup.

#### Update the server

1. Stop it (one `Ctrl+C`, and wait).
2. `just backup`
3. `git pull`, then, when `uv.lock` changed, `uv sync --all-packages --all-groups --extra cuda` (whole:
   without `--extra cuda` it removes the GPU package).
4. `just run-server`, **before any other command**: the start saves the database again if it needs an
   update and then updates it. `just setup-personal`, `just commission` and the enrolment scripts
   also update the database, without that backup.

**The update to Plan 0097 turns the memory on.** Your `.env` wins over the new defaults: a switch
it sets to `false` stays off, and `UVICORN_LIMIT_CONCURRENCY=100` stays `100` until you edit it. A
line it does not have takes the new default at the next start: those memory switches turn on, and
with documents on the document queue too. Before step 4, read the table of section 4 and write
`false` for what you do not want. Nothing of the conversation is recorded without the owner's
`conversation_storage` consent.

#### Stopping the server

Press `Ctrl+C` **once** and wait. The answer in flight is finished and recorded, for at most 30 seconds,
and a backup in progress is waited for (seconds to minutes). A second press does not hurry it: it only
loses the record of that last exchange. With a failing drive the wait can reach one hour: close the window,
and the next start removes the unfinished copy. A scene description takes longer than 30 seconds, so stopping
in the middle of one loses that answer.

#### The laptop's own disk

The backup is sealed; `data/` on the laptop is protected only by the disk's encryption. In a PowerShell
opened as administrator:

```powershell
manage-bde -status C:
```

«Protection On» («Protección activada») is what you want.

#### When the server moves to another machine

Nothing here depends on Windows: the paths are settings and restic runs on Linux and macOS. On Linux an
unplugged disk can leave its mount folder empty, and a `just backup` by hand would then create a
repository on the internal disk: check that the disk is mounted before the first one.

## 4. Feature-flag reference

| Variable | Default | Effect |
|---|---|---|
| `ROBOT_OWNER_UNLOCK_PROMPT` | `false` | Prompt once for the PIN at robot startup (`getpass`) — works in both classic and streaming mode |
| `ROBOT_STREAMING` | `false` | Use `/transcribe/stream` instead of classic `/transcribe` |
| `VISION_ENABLED` | `false` | Server: enables `/vision/describe`, `/vision/respond` scene description (unrelated to face auth) |
| `FACE_AUTHENTICATION_ENABLED` | `false` | Server: attempt face resolution when a frame is attached to a protected turn |
| `FACE_AUTHENTICATION_MATCH_THRESHOLD` | `0.5815` | Stricter, separate match bound for authentication (layered on top of `FACE_MATCH_THRESHOLD`); measured by Plan 0030, provisional |
| `ROBOT_FACE_AUTH_ENABLED` | `false` | Robot: capture and attach one webcam frame per turn |
| `READING_ENGINE` | `rapidocr` | Server: who reads the text for «Iroko, lee esto» (Plan 0090, ADR 0041): `rapidocr` (a small OCR on the processor, about 1 s) or `vlm` (the vision model, 70 to 120 s on the laptop). Any other value fails at startup; there is no fallback from one to the other |
| `VLM_IMAGE_MAX_SIDE`, `VLM_NUM_CTX`, `VLM_NUM_PREDICT_SCENE`, `VLM_NUM_PREDICT_READING`, `VLM_KEEP_ALIVE` | unset | Server: the vision model's allowed settings (Plan 0089). Unset, every vision call is as before; the bench found none that helps on a 2 GB GPU (the frame's size does not change the tokens), so they stay unset. A value Ollama would refuse stops the start. Ollama's own switches (flash attention, KV cache type, loaded-model limit) were not measured and are not recommended |
| `MAX_UTTERANCE_S` | `28` | Robot (its `.env`): the longest clip one turn sends, in seconds (Plan 0080). Keep it below the server's `MAX_AUDIO_DURATION_S` (30), which refuses a longer clip whole before Whisper. At the cap the robot closes the utterance and sends it as it is, so **a story longer than 28 s is cut into turns**. A non-«no speech» 422 from the server is logged apart on the robot as a closed warning |
| `FACE_MATCH_THRESHOLD` | `0.4` | Generic conversational face-recognition threshold (unrelated to authentication) |
| `SPEAKER_AUTHENTICATION_ENABLED` | `false` | Server: after the owner's face matched, consult the speaker resolver once per protected turn and raise the assurance to `strong` on a verified voice; enrolment returns 503 while off, revocation always works |
| `SPEAKER_AUTHENTICATION_MATCH_THRESHOLD` | `0.4834` | Cosine distance to the reference centroid; provisional and in-sample (Plan 0047) |
| `SPEAKER_MIN_REFERENCE_COUNT` | `3` | References required before verification is attempted |
| `SPEAKER_MIN_VERIFICATION_S` / `SPEAKER_MIN_ENROLLMENT_S` | `1.5` / `2.0` | Shortest clip embedded at a turn / accepted at enrolment; the first is a conservative guess, not measured |
| `SPEAKER_MODEL_RETRY_COOLDOWN_S` | `60` | Seconds to wait after a failed speaker-model load before trying again |
| `SPEAKER_EMBED_TIMEOUT_S` | `30` | Longest a protected turn waits for the embedding (the first call also loads the model, about 15 s); on expiry the turn degrades to `unavailable` |
| `SPEAKER_MODEL_CACHE_DIR` | unset | Optional override; defaults to `MODELS_DIR/speechbrain` |
| `MEMORY_ENABLED` | `true` | Server: the whole memory subsystem. Off, generic turns identify nobody, keep no session and touch no store |
| `WORKING_MEMORY_SIZE` | `20` | Upper bound on messages kept in the short-term session (below 2 keeps nothing) |
| `WORKING_MEMORY_MAX_CHARS` | `3000` | Characters of turn content the session may hold; whole oldest exchanges leave first |
| `WORKING_MEMORY_IDLE_SECONDS` | `180` | Seconds without a written turn after which the session is forgotten |
| `MEMORY_CANDIDATES_ENABLED` | `true` | Server: kill-switch of the memory-candidate path and its spoken dialogue (Plans 0062 and 0063; on by default since Plan 0097). Off, nothing is proposed, stored, offered, answered or promoted and every live candidate is voided at the next start-up. On, it needs `MEMORY_ENABLED`, `FACE_AUTHENTICATION_ENABLED` and `SPEAKER_AUTHENTICATION_ENABLED` on the server, `ROBOT_FACE_AUTH_ENABLED` on the robot, plus an enrolled owner face and voice (at least `SPEAKER_MIN_REFERENCE_COUNT` references), or every attempt ends as `strong_unreachable` |
| `MEMORY_CANDIDATE_TTL_SECONDS` | `86400` | How long a candidate lives before it lapses and its value is erased |
| `MEMORY_CANDIDATE_MAX_LIVE` | `5` | Live candidates one person may hold; at the cap a new one is dropped as `capacity`, nothing is evicted |
| `MEMORY_CANDIDATE_VALUE_MAX_CHARS` | `80` | Longest spoken object a candidate may carry; longer is `not_a_taste` |
| `MEMORY_CANDIDATE_MAX_OFFERS` | `2` | Times a candidate may be offered before it lapses (Plan 0063) |
| `MEMORY_CANDIDATE_ANSWER_SECONDS` | `60` | Seconds an offered candidate waits for an answer before it returns to `proposed` and can be offered again (Plan 0063) |
| `MEMORY_CANDIDATE_EXTRACTIONS_PER_HOUR` | `12` | Extraction model calls that may start in any rolling hour; beyond it a turn is dropped as `budget` (one at a time besides: `busy`) |
| `PROFILE_CARD_ENABLED` | `true` | Server: kill-switch of the profile card in the prompt and of «¿qué sabes de mí?» (Plan 0074, ADR 0026; on by default since Plan 0097). Needs `MEMORY_ENABLED`. Off, every prompt, response and wire field is byte-identical to a build without it; on, it reads only for a face-identified speaker at `basic` or more, on the two voice routes, with one audit row per read |
| `CONVERSATION_RECORD_ENABLED` | `true` | Server: kill-switch of the conversation record (Plan 0076, ADR 0027; on by default since Plan 0097). Needs `MEMORY_ENABLED` and the owner's `conversation_storage` consent; off, nothing is recorded and every prompt, response and wire field is byte-identical |
| `CONVERSATION_EPISODES_ENABLED` | `true` | Server: the diary job (needs the record). The segment caps, the two retention clocks, the space cap, the job interval and the summary length are the other `CONVERSATION_*` settings, see the record above |
| `PENDING_TOPICS_ENABLED` | `true` | Server: pending topics and the greeting (Plan 0084, ADR 0037 decisions 2 and 6); needs `MEMORY_ENABLED` and `CONVERSATION_RECORD_ENABLED`. Off: every turn as before |
| `OCCURRED_TIME_ENABLED` | `true` | Server: when a told event happened (Plan 0083, ADR 0037 decisions 3 and 4); needs `MEMORY_ENABLED` and `RECALL_ENABLED`. Off: every recall as before |
| `RECALL_ENABLED` | `true` | Server: kill-switch of recall and of the relatives reader (Plan 0078, ADR 0028; on by default since Plan 0097). Needs `MEMORY_ENABLED` and the record; off, every turn is byte-identical and nothing is indexed |
| `SENSITIVE_READ_ENABLED` | `true` | Server: kill-switch of the owner's sensitive questions by voice (Plan 0079, ADR 0029; on by default since Plan 0097). Needs `MEMORY_ENABLED`, the face on the voice routes and a closed alta; the security level also needs `SPEAKER_AUTHENTICATION_ENABLED`. Off, every read question is byte-identical. The secret rule does not follow it: it runs whenever `MEMORY_ENABLED` is on |
| `ALTA_READ_ENABLED` | `true` | Server: kill-switch of the rest of the alta by voice (Plan 0082, ADR 0037): the contacts' phones, the key holders, «llama a mi contacto 1» (it cannot call; it says so and gives the phone) and devices, mobility, hearing, vision, coverage, dwelling, floor, lift, access and «vive solo» (security level). Needs `MEMORY_ENABLED` and `SENSITIVE_READ_ENABLED`; off, every route is byte-identical |
| `RECALL_MAX_DISTANCE` | `0.43` | Server: the cosine-distance gate of the search by meaning; see «The search and its threshold» above for what it means and how to tune it |
| `EMBEDDING_MODEL` | `granite-embedding:278m` | Server: the model of the recall vectors (768 dimensions); changing it needs a new calibration of `RECALL_MAX_DISTANCE` |
| `HOUSEHOLD_TIMEZONE` | `America/Santiago` | Server: where a spoken day («ayer», «el martes») is cut; an unknown zone stops the server at start-up |
| `PROFILE_CARD_POSITION` | `with_memory` | Where the card sits in the system prompt: `with_memory` (right after the emotion adaptation) or `before_language` (right before the language rule, which stays last); any other value stops the server at start-up. Try both and keep the one the model follows better (acceptance 8 of Plan 0074) |
| `VAD_REPLY_SILENCE_MS` / `REPLY_WAIT_S` | `1600` / `15` | Robot, streaming mode: end-of-speech silence and wait for speech when the robot listens once to the reply to a spoken memory offer (Plan 0067); first values to tune, see the memory dialogue above |
| `BACKUP_ENABLED` | `false` | Server: the daily sealed backup and the one before a database update (Plan 0097); needs `MEMORY_ENABLED`, the two paths below and restic. Off, the server never looks for restic; `just backup` and `just restore` work either way |
| `BACKUP_REPOSITORY` / `BACKUP_PASSWORD_FILE` | unset | Full paths, outside `data/`: the folder of the backups, and the file that holds only their password |
| `RESTIC_EXECUTABLE` | `restic` | The restic program: a name on the PATH or a full path; 0.17.1 or newer |
| `DOCUMENTS_ENABLED` | `true` | Server: the owner's documents and «Iroko, lee esto» (Plan 0088); needs `MEMORY_ENABLED` |
| `DOCUMENT_QUEUE_ENABLED` | `true` | Server: the loading queue of `data/documents/inbox/` (Plan 0093); needs `MEMORY_ENABLED` and `DOCUMENTS_ENABLED` |
| `DOCUMENT_UNCUED_ENABLED` | `false` | Server: consult the documents on a plain question, with no cue (Plan 0096) |
| `UVICORN_LIMIT_CONCURRENCY` | `8` | Server: Uvicorn answers `503` once the open connections reach this number, counting the current one, so `8` serves seven; idle keep-alive connections count, and `/health` and `/ready` get the `503` too. Measured on the laptop ([record](../evals/0097-scale-and-budget.md)) |
| `UVICORN_WORKERS` | `1` | Must stay `1` — owner/face grants are process-local; the server refuses to start otherwise |

**No startup guard between streaming and vision** (Plan 0089): the robot starts in streaming
with server vision on and makes no `/health` call at start. Every flag combination above is safe
to mix; a scene on streaming without the frame's switches speaks the fixed «no puedo mirar»
phrase.

## 5. Where the evidence lives

- Per-plan real-hardware acceptance records: `project-history/acceptance/*`
  (gitignored — local history, never cited as a plan's required reading).
- The combined P0 operator runbook:
  [`p0-runtime-acceptance.md`](p0-runtime-acceptance.md).
- Plan 0061 acceptance (short-term continuity, the face check's cost and the history
  stream measurements, outcomes only):
  [`0061-generic-turn-continuity-acceptance.md`](../evals/0061-generic-turn-continuity-acceptance.md).
- Plan 0062 local smoke (memory candidates: start-up paths on the real database, outcomes
  only): [`0062-memory-candidates-local-smoke.md`](../evals/0062-memory-candidates-local-smoke.md).
- Plan 0063 hardware acceptance (the spoken offer, the explicit answer and the firewall around
  them, outcomes only):
  [`0063-memory-dialogue-acceptance.md`](../evals/0063-memory-dialogue-acceptance.md).
- Plan 0071 acceptance (the seed importer on a database kept apart, outcomes only):
  [`0071-seed-import-acceptance.md`](../evals/0071-seed-import-acceptance.md).
- Plan 0072 acceptance (the guided alta on real hardware and Pipec's real alta, outcomes only):
  [`0072-commissioning-acceptance.md`](../evals/0072-commissioning-acceptance.md).
- Plan 0073 acceptance (the local administration `iroko-admin` on a database kept apart,
  outcomes only): [`0073-admin-acceptance.md`](../evals/0073-admin-acceptance.md).
- What's actually implemented right now, including open gaps:
  [`current-state.md`](../architecture/current-state.md).
- What's authorized to build next: [`docs/plans/README.md`](../plans/README.md).

## 6. What `just setup-personal` actually does, and a dead feature it should not be confused with

Verified 2026-08-26 by reading `personal_setup.py` end to end, not assumed.
This is the **only** thing that answers "Pipec is your owner" — nothing
conversational does this, see below.

### The exact write sequence

```powershell
just setup-personal          # requires run-server/run-robot stopped — single SQLite connection
```

Three writes, in order, all inside `apply_personal_setup()`:

1. **`_confirm_owner_entity`** — `upsert_entity(name=owner_name, type="person")`, then
   `bootstrap_initial_owner(person_entity_id, confirmed_person_entity_id)`. This is
   the actual anchor: one row in `household_role_assignments` with `role='owner'`,
   enforced singleton (`_active_owner_exists()` raises if one already exists).
   Reruns with the same name reuse the same entity — it does not duplicate.
2. **`_confirm_children`** — one entity + one `child_of` relation per name, in
   `entity_relations_v4`, pointed at the owner entity from step 1.
3. **`_confirm_credential`** — hashes the PIN with scrypt (`hash_pin`), stores it
   via `save_owner_pin_credential`. Reusing the same PIN is a no-op; a different
   one rotates the credential.

Everything the rest of this manual's Tier 1/Tier 2 sections depend on — `get_active_role()`,
the PIN unlock, the face resolver's owner check — reads back exactly these three writes.
There is no fourth, hidden mechanism.

### A dead feature that looks like an alternative onboarding — it is not one

The character prompt (`characters/iroko.py`) has a real, well-built conversational
onboarding block:

```
PRIMER ENCUENTRO — acabás de despertar y conocés a una persona del hogar por primera vez:
- Presentate en máximo 2 oraciones...
- Qué preguntar lo indica el PRÓXIMO OBJETIVO más abajo...
- UNA sola pregunta por turno...
```

Backed by an 8-slot checklist (`onboarding.py`): `nombre → fecha_nacimiento → vive_en
→ pareja_de → hijo_de → mascota_de → trabaja_en → le_gusta`. It looks like it should be
the conversational path to "the robot learns who its owner is." **It is not, for two
independent reasons, both verified against the current code:**

1. **It could never create the owner even if it worked.** The gate at
   `text_turn.py`'s `prepare_text_turn()` — the persistent context and the
   onboarding slot are loaded only when `_manual_evidence(...)` is not `None`, and
   a face- or token-identified turn gets the short-term history only
   (`onboarding=False`) — means this interview only starts for an
   ALREADY-identified actor. It was designed as a "get to know you better" layer on top of an
   existing owner, never as the mechanism that establishes one. `just setup-personal`
   has no conversational alternative today.
2. **It is fully disconnected, right now.** The one function that could pass real
   values into it, [`text_turn.py::_memory_prompt_state`](../../server/src/server/text_turn.py),
   builds the legacy memory context and always returns `onboarding=False` and no
   slot (a memory error degrades to a stateless turn). `onboarding.py::next_missing_slot()`
   has zero live callers anywhere in the repo — confirmed by grep, not inference.
   This matches what [ADR-0007](../adr/0007-first-boot-and-default-posture.md)
   flagged as "built, tested, zero production callers" back on 2026-08-19; it is
   still true after everything Plan 0029 added.

Three things look alike and must not be confused: `personal_security_ready` (an
active owner holds the active PIN credential — what `just setup-personal status`
reports), the legacy `onboarding_complete` flag (a separate, never-set meta flag of
this disabled interview) and biometric enrolment (consented face and voice
references). None of them proves that Iroko has learned anything conversationally.

**Do not reconnect this as-is if it ever comes up.** Its checklist reads/writes the
legacy v3 fact tables (`load_entity_with_facts`, `find_facts_by_predicate`), not the
v4 tables (`entity_relations_v4`) `setup-personal` uses — reconnecting it verbatim
would ask "¿tenés hijos?" again and store the answer somewhere `get_children()` never
looks. Any future reconnection needs its own bounded plan: migrate the checklist to
v4, then decide whether it should still gate on an existing owner or be scoped
narrower (e.g. only the optional/non-security slots — birthday, work, likes).

### The symptom this explains: "los hijos son Joaco..." instead of "tus hijos son Joaco..."

Before the deterministic child-name tool existed (or when a question's phrasing
doesn't match the intent resolver's known patterns and falls through to generic
LLM generation), the ONLY path available was free LLM generation over memory
context. That path carries an explicit rule (`_PRESENTATION_GUIDANCE` in
`characters/__init__.py`):

```
- Do not infer relationships, personal facts, or authorization from it.
```

Even with a name available in context, the LLM is forbidden from concluding
"so these are YOUR children" — it has no deterministic authorization to make that
claim. That is structurally why it degrades to third person. The fix is not a
prompt tweak: it's routing the question through the deterministic tool
(`controller.py::_household_tool_plan`, `response = f"Tus hijos son {names}."`,
never touching the LLM), which is what Plans 0021/0025–0028 already built and this
plan's Tier 1/Tier 2 sections describe. If this symptom reappears, the fault is
almost always an unrecognized phrasing in `cognition/intent_resolution.py`, not the
character prompt.

Since Plan 0077 the opposite case is closed lists too: a sentence is protected when it names
the household with «mi»/«mis»/«nuestro» and has the form of a request, unless it asks what
the speaker should do, is for the household or speaks to the robot
(`cognition/household_request.py`, amendment D-22). If the robot answers a story with «La
información familiar autorizada…», or invents an answer to a real request, read the
known limits of the plan first, then add the missing word to the right list with a corpus
row in `tests/fixtures/intent_resolution_es.json`: a request word only if hardware showed
it, because every extra word can cut a conversation again.

## 7. Commissioning and amending the household data (Plans 0070 to 0073)

The household's data (health, contacts, home, relatives, tastes) is loaded once, in the *alta*, and
amended afterwards with a different tool. **Only the owner's tastes and the two name datums**
(`preferred_name`, `address_form`) **are read back by voice** (the profile card, Plan 0074); the
rest waits for CM-5b and later, and a stored phone calls nobody. The catalogue of what is captured is
[`seed-data-pool.md`](../architecture/seed-data-pool.md); the full order of the alta is in
[`server/README.md`](../../server/README.md) and ADR 0024 decision 13.

**The alta (once per robot).** Copy `docs/examples/seed-household.example.toml` to `data/seed/` and
fill it in: it holds real data, git ignores it and it is destroyed after the closing.
Since Plan 0080 the file can tell the mother from the father and the daughter from the son: the
optional tables `[mother]` and `[father]` (a name each), and `side = "daughter"` or `side = "son"`
on a `[[children]]` block (also on an adult child, whose name, guardianship and side are all that is
kept). `[[parents]]` stays for a parent whose side nobody knows; the robot then says it does not
know which of the two it is. These keys change no section status; the same name in two family
tables (the mother and a sibling, say) is refused as `duplicate_name`; a contact may repeat it. The template and its questionnaire are in
[`seed-household.example.toml`](../examples/seed-household.example.toml).

| Step | Command | Server |
|---|---|---|
| Reset the database (it backs up first and honours `BRAIN_DB_PATH`) | `just reset-db` | stopped |
| Create the owner and the PIN, with no children | `just setup-personal` | stopped |
| Guided alta: face and voice, consents, the closing and the acta (it names the next step) | `just commission` | on to enrol, off to close |
| Dry run of the file, then apply it after the owner's review | `just seed-import data/seed/file.toml`, then the same with `--apply --interviewer <label> --role <role> --mode <mode> --disk-encryption <yes\|no\|unknown>` | stopped |

**The profile card in the alta (step 0 of ADR 0024 decision 13).** Before the closing, after the
import, check that the server's `.env` does not set `PROFILE_CARD_ENABLED=false` (it is on by
default since Plan 0097), start the server yourself and ask «¿qué sabes de mí?» with the owner's face in frame: the robot must list what was loaded. There is
no automated test turn on purpose; the person who commissions the robot answers `si` to the
readiness question of the `answer_profile` capability (supported, configured, verified) only after
hearing the answer. A capability that is not verified keeps its verdict `blocked_by_hardware`.

**Amending after the closing.** Once the alta is closed the importer refuses to run. Use
`just admin` (the `iroko-admin` tool) with the server stopped:

```powershell
just admin list                 # the pool, the relations and the contacts, with their row ids
just admin status               # the acta's frozen sections beside the rows now, and the recomputed readiness
just admin add likes            # the value is typed at the prompt, never as an argument
just admin change preferred_name
just admin revoke literal 7     # a row id from `list`; kinds: literal, relation, contact
just admin change-contact 2     # a new phone for contact 2 (typed at the prompt)
just admin label-parent 3 mother   # the side of a parent, from the row id `list` shows (Plan 0080)
just admin label-child 5 daughter  # the side of a child
just admin audit                # every operation, with no value, name or phone
```

- A write to medical, location or security data, or to a contact, asks the owner's PIN (typed
  without echo); a `revoke` always asks it. Every write asks `SI` to confirm, and `--dry-run` writes
  nothing.
- A revoke is history, not a deletion: the row stays and nothing serves it. Forgetting is CM-6.
- **Telling the mother from the father, the daughter from the son** (Plan 0080). A parent loaded
  under `[[parents]]` (or by an older file) has no recorded side, and the robot says so instead of
  guessing, and a child without a side is not told apart either. To record the side:
  1. Stop the server and **back the database up first**: copy the file named in the first line of
     the output (`Base de datos: ...`) together with its `-wal` and `-shm` files, the same copy
     `just reset-db` makes before it resets.
  2. `just admin list`: it prints every relation with a row id and, beside it, the other person's
     name (that is how you tell the rows apart; the name appears only on your terminal).
  3. `just admin label-parent <relation_id> mother` (or `father`) on a `has_parent` row, or
     `just admin label-child <relation_id> daughter` (or `son`) on a `child_of` row. It asks the
     owner's PIN and `SI`, writes one audit row (`change`, `pool_relation`, the new relationship and
     no name) and, for a parent, replaces the row by `has_mother` or `has_father`. `label-parent`
     also takes a row that already says `has_mother` or `has_father` and switches it to the other
     side (the same person, the old row revoked).
     A child who is **also a care contact** can be labelled too: `label-child` accepts the child's
     `child_of` row whether or not the person is on the contact list (a first run refused it with
     `role_conflict` and was fixed in `71945d3`).
  4. It **refuses** (it prints a closed reason and writes nothing) a row that is not an active
     relation of the owner (unknown, revoked or another owner's: `not_an_active_relation`), a row of
     the wrong kind (`wrong_relation_kind`: a sibling row, or `label-child` on a parent) and a person
     who already has a side, or a row already labelled with the side you ask for
     (`already_labelled`).
  A mistaken label is undone by labelling again: for a parent, run `just admin label-parent
  <relation_id> <the other side>` on the `has_mother` / `has_father` row `list` shows; for a child,
  `just admin revoke relation <marker id>` (the `daughter_of` / `son_of` row from `list`) and then
  `label-child` again. Do not revoke a parent row: adding a relative after the closing has no path
  yet (roadmap, cross-cutting table).
- `add` and `change` edit the owner's own fields. **Adding a new contact, child or pet after the
  closing has no path yet** (roadmap, cross-cutting table).
- It refuses to run if the server answers `/health`, the database is missing or the schema is behind
  (`just setup-personal status` shows the version), and it never creates or migrates a database.

**The database's health and the backup before an upgrade (Plan 0085).**

- `just db-health` (the same as `just admin health`) checks the database with the server stopped,
  asks for no PIN and prints counts only. It exits `0` when `integrity_check`, the foreign key check,
  the FTS5 check, the orphans (vectors without a unit, units without an FTS row, face vectors
  without a profile, derivatives whose turn exists but is not linked) and the rows outside the time
  format are all `0`, and `1` on any fault. Units without a vector and units of another model are
  printed, not faults: they are a backlog the next index pass clears. Run it after an upgrade and
  whenever a start looks wrong. The meaning of every table is in the
  [data dictionary](../architecture/data-dictionary.md).
- **Before an upgrade that brings a migration**, with the server stopped, copy the database (the
  file with its `-wal` and `-shm`) to `data/backups/pre-<plan>-<YYYYMMDD-HHMMSS>/` and prove it:
  restore it into a scratch folder, open it and compare `integrity_check`, the schema version and
  the table counts. Start the server (the migrations run on start), speak a short script, stop it,
  run `just db-health`, then make the `post-<plan>-<stamp>` backup and prove it the same way.
- **Delete the `pre-<plan>` backup only after** a `post-<plan>` backup has been restored and opened
  with health exiting `0` **and** the owner accepts the result. Until then it is the rollback
  (with the previous version of the code). Never keep a restored scratch copy: it holds real data.
- `$env:BRAIN_DB_PATH` lives in one terminal. Read the first line of the output (`Base de datos: ...`)
  before you write: it names the database the command is about to use.
