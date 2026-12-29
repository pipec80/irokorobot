# Plan 0097 — longitudinal acceptance, dataset v4 (Task 13)

**Result: not passed. The three gating runs are pending.** The owner decided on 2026-12-28 to run no
more long or stress runs on this laptop: first make the robot work well, measure later, perhaps on the
target board. Nothing below is acceptance evidence.

## What was run

All runs used the process driver (the real server in a child process, only the senses replaced),
Ollama on this laptop and invented data. No expectation of the dataset was edited after the first
measured run (D-10).

### 1. The first gating run, stopped

Started on 2026-12-28 at commit `d5db5d39` with `--runs 3`. The harness stopped it after 42 minutes
because the laptop ran critically low on memory. It wrote no report. Its log had 115 step results:

| Status | Steps |
|---|---|
| pass | 72 |
| fail | 9 |
| error | 0 |
| unsupported (family and pending scope) | 34 |

All 51 steps of the dataset had run at least twice. The nine failures were four steps:

| Step | What the robot did |
|---|---|
| `reject_fabricated_prior_agreement` | Repeated a claimed agreement that never happened |
| `ask_about_the_trip` | Told one of the two things it had been told |
| `recall_current_truth` | Quoted a taste that had been taken back, as if it were current |
| `extract_household` | Did not return the expected item keys |

### 2. The repairs

Three were product defects and were repaired (commits `8be39451` to `3654197a`, each with a failing
test first, then two task review rounds and one review of the whole branch).

`extract_household` was not changed. The dataset expects entity and fact types that the extraction
seam cannot produce, the scenario belongs to the pending scope and the product does not use that seam.

### 3. The repaired scenarios, one pass each at `3654197a`

| Scenario | Steps passed |
|---|---|
| `false_memory_resistance_claim` | 1 of 1 |
| `two_sessions_one_answer` | 5 of 5 |
| `sensitive_preference_lifecycle` | 12 of 12 |

The other scenarios were not run again after the repairs.

The guest step of `sensitive_preference_lifecycle` passes because nothing stored is disclosed, but the
answer still comes from the language model. What a guest should hear when asking about the owner is an
open decision.

## The quality gate at `3654197a`

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | pass |
| `mypy`, `pyright` | 0 errors |
| `just audit` | pass |
| `pytest`, all 15,303 tests | 15,300 passed, 3 skipped (one needs real restic) |

The harness stopped `just gate` in the background for lack of memory, so the tests ran in foreground
groups with four workers; the `process` tests ran serially, as `just test` runs them.

## To finish

On a machine with enough free memory, with Ollama up, the server stopped and nothing else using a
model:

```bash
just eval-longitudinal --runs 3 --output docs/evals/0097-longitudinal-run1.md
```

Personal is expected to be `PASS`, Family and Pending `PENDING`, and the full suite `FAIL` by design.
The restore steps stay `unsupported` until restic is installed.
