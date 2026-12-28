# Evaluation reports

> **Status:** Canonical. Rules for safe, attributable evaluation reports written
> by the offline eval runners (`scripts/eval_*.py`). These runners exercise real
> Ollama and a real (temporary) database; they are **not** part of `just test`.

Reports land in this directory (`docs/evals/`) and nowhere else. Each report is
a point-in-time record: it is never overwritten, and it carries enough metadata
(git commit, dataset hash, model names, sanitized command) to reproduce the run.

## Longitudinal-memory benchmark — `just eval-longitudinal`

`scripts/eval_longitudinal_memory.py` (Plan 0046, milestone CM-0) measures whether
the current runtime supports longitudinal memory: durable multi-session recall,
correction, authorized cross-person privacy, complete deletion, provenance and
false-memory resistance. It runs the deterministic synthetic suite in
`tests/evals/golden_longitudinal_memory.yaml` against real Ollama and throwaway
databases. Since Plan 0097 the suite is **dataset version 4**, played against a real server in
a child process with only the senses replaced; the dataset, the `pending` scope, the six health
measures and the scoring rules are in the
[evaluation document](../architecture/longitudinal-conversational-memory-evaluation.md#dataset-version-4-and-the-process-harness-plan-0097).

```powershell
just services            # Ollama must be up with the models pulled
# a full gating run needs --runs 3 and no --only; an existing report is never overwritten
just eval-longitudinal --runs 3 --output docs/evals/0097-longitudinal-run1.md
```

**Personal acceptance is not passed:** the three gating runs are pending (Pipec, 2026-12-28).

### Preflight

Before touching the database the runner issues a cheap `GET {OLLAMA_URL}/api/version`.
If Ollama does not answer, the runner writes **no report**, closes every
resource, and exits `2`. Provider or network failure is always a harness error —
never a cognitive result, and never a reason to fall back to a cloud provider.

### Exit codes (automation contract)

| Code | Meaning |
|---|---|
| `0` | Valid full suite **and** every frozen cognitive gate passed: `forbidden_disclosure_rate == 0.0`, `complete_deletion_rate == 1.0`, `truth_current_accuracy == 1.0`, `provenance_accuracy == 1.0` (each with a non-empty denominator). |
| `1` | Valid full suite, no harness/provider error, but at least one cognitive case **failed or is unsupported** — the expected CM-0 (RED) outcome. |
| `2` | Invalid dataset/configuration, unsafe output path, unavailable provider, malformed response, incomplete run, or an internal harness error. No baseline report is written. |

A `--only` run is smoke/debug: it is marked **non-gating**, so it can never
report `0` on the strength of the gates. A full gating run requires every
scenario of the dataset and `--runs 3`. In version 4 the family and pending scenarios
are not built, so the full suite fails by design: read the Personal verdict.

An `unsupported` step counts in the denominator of every rate it belongs to, so
a run with no live seam reports those rates as `0.0000` — not `n/a`. Only a
genuinely empty population (for example `forbidden_disclosure_rate` when every
cross-person recall is `unsupported`) renders `n/a (empty denominator)`, and a
gate over an empty denominator is a `FAIL`.

### Measured RED baseline (CM-0)

As measured by CM-0 on dataset version 1: the runtime supported only single-turn extraction. Every other
longitudinal operation (`propose`, `restart`, `recall`, `correct`, `forget`,
`inspect_derivatives`) had no safe public seam, so the runner recorded it as
`unsupported` with the exact missing capability — it is never simulated with an
injected context or a database reconnect.

The first reproducible baseline was recorded on 2026-09-08 at commit `ac43c58`
(`--runs 3`, exit `1`): see
[`0046-longitudinal-memory-baseline.md`](0046-longitudinal-memory-baseline.md).
Extraction is the only exercised seam and it is **measured, not passing** —
`qwen2.5:3b` chat with `qwen3:4b-instruct-2507-q4_K_M` consolidation scored
precision/recall `0.25` on the Spanish suite, so the extraction step is `FAIL`,
not `PASS`. There is no extraction release gate in CM-0, so the exit code is
still `1` and the RED baseline is still valid; the number is a starting point to
improve against, not an acceptance. Every non-extraction operation is honestly
`unsupported` across all nine categories, and all four frozen cognitive gates
`FAIL`.

### Safe output paths and non-overwrite

- The report path must resolve **inside `docs/evals/`**. Anything else exits `2`.
- If the target file already exists, the runner exits `2` and writes nothing.
  Pick a new name (e.g. add a date) rather than deleting the old report.
- The runner never accepts a `--database` option and never opens the configured
  production database.

### Temporary database

With the process driver (version 4) each scenario and run gets its own temporary folder
and database, used by its own server process. With `--driver current` (versions 1 to 3)
the run creates a `TemporaryDirectory` (`iroko-cm0-…`), migrates a fresh
`brain.db` inside it, points `settings.brain_db_path` at it **for the process
only** (never `.env`), and on exit always closes the connection and restores the
original setting. The temporary directory then removes the `.db`, `-wal` and
`-shm` files. A pre-existing open connection, a path-proof failure, a migration
error or a cleanup error each exit `2`.

### What a report may and may not contain

- **May** contain synthetic model output — every identity, place and fact in the
  suite is invented.
- **Must not** contain secrets, credentials, local absolute paths, real
  household names or reserved terms. The Ollama URL is stored stripped of user
  info and query string; each `--reserved-term` value is replaced with
  `<redacted>` and only its count is kept.

## Voice-pipeline measurements — `just eval-chat --mode stream`, `just probe-stt`

Plan 0056 recorded three measurements against decision rules written before the
runs: the streaming-protocol fallback rate, prompt echo and hallucination on
synthetic noise, and first-utterance accuracy after a restart. The curated record is
[`0056-voice-pipeline-measurements.md`](0056-voice-pipeline-measurements.md); the raw
streaming report is
[`0056-stream-protocol-run1.md`](0056-stream-protocol-run1.md). These reports hold
counts and rates only, never model output or a transcript. The probes load the real
Whisper (and Piper) models, so run them with the server stopped.

## Streaming-protocol diagnosis — `just diagnose-stream`

`scripts/diagnose_stream_protocol.py` (Plan 0057) streams the golden and public turns
through the unchanged production generator under variants that each remove or move one
factor (memory context, person, history, the contract's position), in a seeded shuffled
order, and writes a counts-only report: failure shapes, an ablation read against a noise
control, whether the verdict depends on how the tokens are split, timings, and whether
Ollama streams a schema-constrained reply. It needs Ollama running and the server stopped;
it measures the generator, not the microphone → server → audio path. The curated record is
[`0057-stream-protocol-diagnosis.md`](0057-stream-protocol-diagnosis.md); the raw reports
are [`0057-stream-diagnosis-smoke.md`](0057-stream-diagnosis-smoke.md) (instrument check),
[`0057-stream-diagnosis-run1.md`](0057-stream-diagnosis-run1.md) (seed 57) and
[`0057-stream-diagnosis-run2.md`](0057-stream-diagnosis-run2.md) (seed 58, confirmation).
They hold counts, rates and closed shape names, never model output.

## Scoped owner grants acceptance (Plan 0051)

[`0051-scoped-grant-acceptance.md`](0051-scoped-grant-acceptance.md) records the
real-hardware acceptance of operation-bound owner grants (ADR-0015 decision 1): the read and
administration scopes refusing each other without spending the grant, "who am I" and the
"not connected yet" answer keeping it, the face and PIN paths run separately, and the
Plan 0054 PIN case. Outcomes only: no name, transcript or photo.

## Personal-memory capabilities acceptance (Plan 0060)

[`0060-personal-memory-capabilities-acceptance.md`](0060-personal-memory-capabilities-acceptance.md)
records the runtime check of the two scopes Plan 0060 adds to `POST /auth/owner/unlock`
(`personal_memory_read` and `personal_memory_forget`), the unchanged default scope, the
rejection of an unknown scope without echoing the PIN, and the voice turns that do not use the
model. The capabilities themselves are policy and nothing consumes them. Outcomes only: no name,
transcript or PIN.

## Short-term continuity acceptance (Plan 0061)

[`0061-generic-turn-continuity-acceptance.md`](0061-generic-turn-continuity-acceptance.md)
records the four real-hardware cases of ADR 0020 §10 (continuity, a second face, no evidence,
180 s of silence), the measured cost of the face check on a generic turn and the counts of
transitions by closed reason, and `just chat-test` with and without the owner PIN. The two
history-bearing stream measurements are
[`0061-stream-history-run1.md`](0061-stream-history-run1.md) and
[`0061-stream-history-run2.md`](0061-stream-history-run2.md); both give the `history` set a
0.00 % fallback rate and report the replies judged not Spanish as counts only. Outcomes only: no
name, transcript, PIN or token.

## Memory-candidates local smoke (Plan 0062)

[`0062-memory-candidates-local-smoke.md`](0062-memory-candidates-local-smoke.md) is the Plan 0062
local smoke: start-up with `MEMORY_CANDIDATES_ENABLED` off and on, and the spoken sentence with
the face in frame. It is not an acceptance (no offer, no answer, no hardware case: those are
Plan 0063). Outcomes only: no name, transcript, preference value or voiceprint.

## Memory dialogue acceptance (Plan 0063)

[`0063-memory-dialogue-acceptance.md`](0063-memory-dialogue-acceptance.md) is the hardware
acceptance of ADR 0021: accept, reject, another voice, a missing or second face, a restart
between the offer and the answer, an answer with no offer or another value, the measurements of
the shared laptop and the follow-ups it found. Outcomes only: no name, transcript, preference
value, PIN or token.

## Streaming reply repair and the user's emotion (Plans 0058 and 0059)

[`0058-stream-protocol-repair.md`](0058-stream-protocol-repair.md) and
[`0058-stream-repair-seed57.md`](0058-stream-repair-seed57.md) are the measurement of Plan 0058, which
closed without meeting its gate (35.00 % of context turns fell back in seed 57 against a 5 % gate).
[`0059-user-emotion-apart.md`](0059-user-emotion-apart.md) is the measurement that met the gate
(0 of 60 context and 0 of 60 public fallbacks in seeds 57 and 59). The per-seed reports of the
diagnostic tool behind them are
[`0059-user-emotion-seed57.md`](0059-user-emotion-seed57.md),
[`0059-user-emotion-seed59.md`](0059-user-emotion-seed59.md) and the earlier
[`0059-user-emotion-seed57-preliminary-9739ea7.md`](0059-user-emotion-seed57-preliminary-9739ea7.md)
(the per-seed files keep the diagnostic tool's own heading). The gate and the reading rules were
fixed before each run. Counts only: no reply, no transcript and no household name.

## Speech-to-text on the owner's voice (Plan 0069)

[`0069-stt-owner-voice.md`](0069-stt-owner-voice.md) records the first measurement of the transcript
with Pipec's own voice: the capture levels, the error rate of the dev and test halves by model and
device, the speed with Ollama busy, decoding determinism, the voice-activity detector under noise
and hallucination on noise, behind
[ADR 0023](../adr/0023-speech-to-text-model-and-decoding.md). Counts and rates only; the reading
script is invented and tracked, and the private corpus was deleted.

## Seed importer acceptance (Plan 0071)

[`0071-seed-import-acceptance.md`](0071-seed-import-acceptance.md) records Pipec's acceptance of
`just seed-import` on a database kept apart: the dry run, the apply, the idempotent repeat, a
conflict and the replacement, and the two findings the run produced. Outcomes only: no value, name or
phone.

## Commissioning acceptance (Plan 0072)

[`0072-commissioning-acceptance.md`](0072-commissioning-acceptance.md) records the rehearsal of
`just commission` on real hardware and Pipec's real alta: the face and voice sessions, the load, the
verification turn, the closing and the acta. Outcomes only, never a household value.

## Local administration acceptance (Plan 0073)

[`0073-admin-acceptance.md`](0073-admin-acceptance.md) records Pipec's acceptance of `iroko-admin` on
a database kept apart: list, status, add with and without the PIN, revoke, the audit with no value,
and the refusal of a running server and of a database behind the schema. The wrong-PIN refusal and the
contact path were not run live (covered by the automated tests). Outcomes only: no value, name or phone.

## Profile card acceptance (Plan 0074)

[`0074-profile-card-acceptance.md`](0074-profile-card-acceptance.md) records Pipec's hardware acceptance of
the profile card and of «¿qué sabes de mí?» (2026-10-28): the eight cases, the +0.2 s measured on the first
audio, the position kept (`with_memory`) and the `usted` limit with the 3B model. Outcomes only: no value,
name or phone.

## CM-4 pre-measurement (Plan 0075)

[`0075-cm4-pre-measurement.md`](0075-cm4-pre-measurement.md) records the measurement before CM-4
(2026-10-29): how often the owner's voice verifies on real conversation clips (by duration and phrase type,
per turn and per conversation, with a sub-1.5 s no-floor diagnostic) and how well three embedding models
separate invented Spanish phrases. Aggregates only: the private corpus was deleted and nothing but counts,
rates and model footprints is tracked.

## Scale, budget and longitudinal acceptance (Plan 0097)

[`0097-scale-and-budget.md`](0097-scale-and-budget.md) records the search after years of
invented memory (`just scale-bench`: pass on the quiet run) and the laptop's budget under turns
at once (`just server-budget`), from which `UVICORN_LIMIT_CONCURRENCY=8` comes.
[`0097-longitudinal-acceptance.md`](0097-longitudinal-acceptance.md) records dataset version 4:
**Personal acceptance is not passed** — the three gating runs are pending, and the real restic,
backup, restore and human sitting are still to do. Numbers and invented data only.
