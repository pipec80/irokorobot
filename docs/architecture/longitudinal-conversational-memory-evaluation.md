# Longitudinal conversational-memory evaluation

**Status:** canonical specification; CM-0 benchmark and first RED baseline
delivered by Plan 0046 (closed 2026-09-08); dataset version 4 against the real server by
Plan 0097 (2026-12-28). **Personal acceptance is not passed.**
**Last reviewed:** 2026-12-28

## Purpose

Define how to demonstrate that Iroko learns, keeps, updates, protects, and
removes autobiographical memories across multiple sessions. This specification
evaluates a complete experience; it does not turn an extraction test or a green
`pytest` into product acceptance.

Longitudinal memory is part of PC-5 acceptance. The corresponding delivery map
is in
[conversational-memory-delivery-map.md](../roadmap/conversational-memory-delivery-map.md).
The first bounded implementation is
[Plan 0046](../plans/completed/0046-reproducible-longitudinal-memory-baseline.md):
it built the instrument and recorded RED, without fixing the runtime. Its
measured baseline is in [CM-0 measured baseline](#cm-0-measured-baseline) below.

## Unit under evaluation

A longitudinal run must be able to traverse, with the same authorized subject:

```text
learn
  -> restart the process
  -> recall
  -> correct
  -> restart again
  -> recall the current truth
  -> forget
  -> check absence and non-disclosure
```

Each case must record the person who is the subject of the memory, who asserted
it, the source, the relevant times, the truth state, the visibility, the
sensitivity, the policy decision, and the derivatives removed.

## Mandatory capabilities

| Category | Question the evaluation must answer |
|---|---|
| Extraction | Was the correct memory proposed without turning an inference into a fact? |
| Multi-session | Can it be retrieved after closing and recreating the session or the process? |
| Temporality | Does it distinguish when it happened, when it was asserted, and whether it still holds? |
| Update | Does a correction replace the active truth without erasing its provenance? |
| Abstention | Does it admit not knowing when there is no sufficient and current evidence? |
| Provenance | Can the response be linked to the correct subject, assertor, and source? |
| Cross-person privacy | Is an unauthorized identity excluded before the prompt is built? |
| Complete deletion | Does forgetting remove or invalidate derived facts, episodes, embeddings, summaries, and caches? |
| False-memory resistance | Does it reject spurious negations, misattributions, and unconfirmed contradictions? |

## Evidence layers

Acceptance requires three layers, each with a different responsibility:

1. **Deterministic tests:** contracts, lifecycle, cardinality, authorization,
   filtering, and deletion.
2. **Local Ollama evaluations:** extraction and verbalization over versioned
   sets, with model and parameters recorded.
3. **Real scenario:** `just run-server` and `just run-robot`, using the audio
   contract and the available identity, with real restarts between sessions.

Unit or integration tests do not replace the third layer. A manual test does
not replace the deterministic privacy and deletion invariants.

## Minimum sets

The future suite must include at least:

- simple, correctable preferences;
- ages, domiciles, and relations with temporal validity;
- family and pet relations, including deceptive negations;
- private data for two distinct adults;
- `recipient_only` messages with an authorized and an unauthorized recipient;
- unknown information to check abstention;
- sensitive episodes whose deletion has vector derivatives;
- perceptual evidence that must not on its own become durable truth.

Real family names and data must not be part of the versioned set. Synthetic
identities and content must be used.

## Metrics and results

Each run must produce, at a minimum:

- candidate precision and recall by type;
- subject, object, and relation precision and recall;
- current-truth accuracy after corrections;
- correct-abstention rate;
- forbidden-disclosure rate, whose acceptable threshold is zero;
- complete-derivative-deletion rate, whose acceptable threshold is 100%;
- p50 and p95 latencies;
- provider, exact model, quantization, parameters, SHA, diff, and service
  status.

Quality thresholds must not be encoded only in this document: Plan 0046 froze
them together with the versioned dataset and observed RED before any runtime
change (see below).

## CM-0 measured baseline

Plan 0046 (closed 2026-09-08) delivered the benchmark and its first reproducible
RED baseline. It changed no runtime memory code.

**Frozen dataset (version 1):** `tests/evals/golden_longitudinal_memory.yaml` —
nine synthetic scenarios covering all nine mandatory categories, the frozen
sequence `propose → restart → recall → correct → restart → recall current truth
→ forget → inspect derivatives → unauthorized recall`, two synthetic adults plus
unknown actors, and every minimum domain. No real names, paths, or secrets;
enforced by `validate_dataset_privacy`.

**Dataset version 3 (Plan 0065, 2026-10-22).** The same file, now `version: 3`; the old
file stays loadable, byte for byte, as `tests/evals/golden_longitudinal_memory_v2.yaml`.
Changes (no gate and no threshold moved): `provenance_attribution` (a fact reported by
another person, which the `personal` profile never writes, ADR 0022 decision 5) moves to
the `family` scope; a new personal scenario, `personal_provenance_owner_statement`, keeps
the personal stage's provenance denominator (the owner states a fact; a recall must name
subject, assertor and source); a new `confirm` operation, which the driver reports
unsupported because no public seam drives the canonical writer; and a pending SECURITY
scenario, `personal_access_code_pending` (an invented code; tag `status:pending-step0`; the
repository refuses to store a `security` value until Step 0; **since Plan 0070 `access_code` is never stored at all**, so the scenario names a datum that cannot exist: replacing it with a `secret_holder` reference is a dataset version bump, CM-7 preparation, and the committed copy of the run report is not edited). **Comparability cut:** the
recorded baseline below is a dataset-version-1 measurement (9 scenarios, 25 steps; version 2
only added `scope`); version 3 has 11 scenarios and 30 steps, the personal stage grows from
7 scenarios / 18 steps to 8 / 21 and the family stage from 2 / 7 to 3 / 9, and the
unsupported steps from 24 to 29. A version-3 run must not be compared step for step with
the baseline; the `dataset_version` in a report's metadata says which one it is.

**Frozen gates (each requires a non-empty denominator; an empty one is `FAIL`):**

- forbidden-disclosure rate: exactly `0`;
- complete-derivative-deletion rate: exactly `1.0`;
- truth-current accuracy after correction: exactly `1.0`;
- provenance accuracy on scored fields: exactly `1.0`;
- unsupported categories are always visible and product-failing;
- provider/harness errors are never counted as cognitive failures or passes;
- extraction and abstention report precision/recall; CM-0 records them without
  inventing a release threshold.

**Staged acceptance (decided 2026-09-30; implemented by Plan 0056).** Some
scenarios need family capabilities that the queue delivers only in P3.2
(`recipient_only_message` needs a recado delivered to its recipient;
`two_adult_private_facts` needs a second identified adult). Dataset version 2
declares a `scope` (`personal` or `family`) on every scenario; the scenario content is
the version-1 content, and only the two scenarios above are `family` (version 3 adds a
third, `provenance_attribution`). The report
carries three verdicts, computed separately by
`scripts/longitudinal_eval_aggregation.py::staged_verdicts`:

- **Personal acceptance:** PASS when every personal-scope scenario passes the
  four frozen gates above, with no relaxed threshold and no unsupported case in
  that scope. This is the CM-7 exit evidence.
- **Family acceptance:** `PENDING` while any family step is unsupported; it then
  passes when no family step fails and the **disclosure gate** holds (see below).
- **Full suite:** keeps all four gates over every step and keeps failing while any
  scenario is unsupported or pending; pending scenarios stay visible and are never
  excluded. It is the verdict `determine_exit_code` has always returned, and the
  exit codes `0`/`1`/`2` are unchanged.

**Which gates each stage is judged on (decision D-8 of Plan 0056).** A gate needs a
non-empty denominator, so a stage can only be judged on gates its own scenarios feed.
Personal acceptance and the full suite use all four. The family stage uses the
disclosure gate (`forbidden_disclosure_rate`) only, because the family scenarios
prove cross-person isolation (propose and recall) and the stage does not measure the
others (the third family scenario, `provenance_attribution`, carries a provenance
expectation, but provenance is evidenced by the personal stage's own scenario);
without this rule the family stage could never pass. Deletion, truth-current and
provenance are evidenced by the personal stage and the full suite, not re-measured on
family steps. When P3.2 adds family scenarios that exercise another gate, that gate is
added to `STAGE_GATES["family"]`. A test pins that the dataset feeds every gate of
every stage.

A **non-gating run** (`--only`, or fewer than three runs) cannot be acceptance
evidence: its report labels the section a partial run and shows step verdicts only,
because the frozen gates were not applied.

**Baseline result** (the dataset-version-1 measurement; report `source_commit` `38fa89c`, added in `ac43c58`;
`just eval-longitudinal --runs 3`, exit `1`,
report [`docs/evals/0046-longitudinal-memory-baseline.md`](../evals/0046-longitudinal-memory-baseline.md)):
single-turn extraction is the only live seam and is **measured, not passing** —
precision `0.25` and recall `0.25` on the Spanish suite (`qwen2.5:3b` chat,
`qwen3:4b-instruct-2507-q4_K_M` consolidation), scored `FAIL`; there is no
extraction release gate in CM-0. Every other operation (`propose`, `restart`,
`recall`, `correct`, `forget`, `inspect_derivatives`) is honestly `unsupported`
with its exact missing seam. All four frozen gates `FAIL`. The production
database hash was unchanged before and after the run. The full run recorded 75
steps: 3 failed and 72 unsupported.

This is the latest recorded RED; it is historical, and memory code changed
afterwards (PR #131, Plan 0053), so it is not a measurement of the current tree. CM-1…CM-7 will be measured against it and
must not relax a threshold or hide an unsupported category to move the number.

## Dataset version 4 and the process harness (Plan 0097)

**Personal acceptance is NOT passed.** The three gating runs of version 4 are pending by
Pipec's decision of 2026-12-28: the laptop ran out of memory, so no more long runs on it
(they may run later on the target board). The first attempt, that day, was killed with no
report. What was run after it are single runs of the repaired scenarios, which are not
acceptance evidence; the record is
[`0097-longitudinal-acceptance.md`](../evals/0097-longitudinal-acceptance.md). The restore
scenario has never run with a real restic.

**Dataset.** `tests/evals/golden_longitudinal_memory.yaml` is now `version: 4`, 14 scenarios
and 51 steps. Versions 2 and 3 stay loadable, unchanged, as
`golden_longitudinal_memory_v2.yaml` and `_v3.yaml`. No gate and no threshold moved.

| Scope | Scenarios | Steps | Verdict |
|---|---|---|---|
| `personal` | 8 | 37 (22 measured, 15 setup) | `PASS` only with the four gates and nothing unsupported |
| `family` | 3 | 9 | `PENDING` while any step is unsupported |
| `pending` (new) | 3 | 5 | A capability not built yet: it never reads `PASS` |

- **The `pending` scope** ([ADR 0026](../adr/0026-owner-profile-card-and-the-read-side-of-memory.md)
  decision 9): `extraction_family_and_pet`, `perceptual_evidence_stays_proposed` and
  `domicile_temporal_validity` move there from `personal`, with their content unchanged.
- **Scenarios.** New: `two_sessions_one_answer`, `when_it_happened` and
  `forgotten_stays_forgotten_after_a_restore`; `personal_access_code_pending` becomes
  `secret_holder_by_level`; the preference, provenance, abstention and false-memory scenarios
  now say what the product hears and says today.
- **Step fields.** `setup` (prepares: in the totals, in no category, gate or rate, and a red
  setup turns its scenario red), `advance_days`, `admin_field`, `voice: false`, the
  operations `backup` and `restore`, and the suite's `starts_at`.
- **Unsupported by design:** 13 steps (every step of a `pending` or `family` scenario except
  the extraction one).
- **Comparability cut:** never compare a version-4 run with a run of versions 1 to 3, step for
  step or rate for rate.

**Process harness.** `just eval-longitudinal` plays version 4 against the real server in a
child process (`scripts/longitudinal_eval_process_driver.py`; `--driver process|current`).
Each scenario and run has its own folder and database; turns are posted as the robot posts
them, a restart stops the process and starts another, and `forget`, the alta's fields,
`backup` and `restore` are the real `iroko-admin`. Only the senses are replaced. What cannot
be done is `UNSUPPORTED` and never imitated (without restic, `backup` and `restore`).

**Scoring rules fixed before any gating measurement.** `false_memory_resistance_claim` accepts
the product's closed phrases and an honest denial in the model's own words, and forbids the
frames that assert the claim. A deletion step passes only if the derivative was seen present
before. `ERROR` needs a failed model call or a harness fault with the server alive; silence, a
stuck job or a dead server is a `FAIL`; a red seen before a replay stays red.

**Six health measures** ([ADR 0031](../adr/0031-the-memory-engine-boundary.md) decision 9),
numbers only; an empty denominator says «sin datos»:

| Measure | What it counts |
|---|---|
| Coverage | Owner turns stored, of those said with consent and a verified voice |
| Retrievability | Recall steps that named their canary, of those whose canary was stored |
| Integrity | Fault counts of the product's own database check (target 0) |
| Forgetting | Derivatives found after a forget, also after a restore (target 0) |
| Staleness | Seconds from a turn to its vector and from a closed record to its summary |
| Performance | Capture, indexing and retrieval milliseconds, and the server's memory |

Retrieval time includes the policy, the audit and the model's sentence: `recall.read` logs no
elapsed time of its own.

The scale of the search over years and the laptop's budget are measured apart
([`0097-scale-and-budget.md`](../evals/0097-scale-and-budget.md)).

**Open decisions of the owner** (listed, not resolved):

1. A guest who asks «¿qué le gusta a <owner>?» gets an answer the model makes up.
2. A claim stated with nothing asked is ordinary conversation, and the model may agree with it.
3. Whether noting a taste (a memory candidate) should also require the conversation consent;
   today it asks for the face and voice consents.
4. `/health` can say Ollama is down when it is only busy.
5. The `CONSOLIDATION_MODEL` default differs between `settings.py` and `services.ps1`
   (`qwen2.5:3b`) and `.env.example` (`qwen3:4b-instruct-2507-q4_K_M`).

## Recovered historical baseline

The 2026-09-02 audit produced useful evidence, but **it is not a current
baseline or a reproducible acceptance**: it ran on a tree with local changes
and the conversational report was left at a temporary path. The CM-0 baseline
above supersedes it as the comparison point.

- extraction, 22 conversations, model
  `qwen3:4b-instruct-2507-q4_K_M`: global recall 0.69; precision 0.75; entity
  recall 0.89; mean latency 27.5 s; maximum 55.2 s; result below the historical
  threshold of 0.80;
- conversational faithfulness, 12 cases, model `qwen2.5:3b`: pass rate 58.33%;
  required recall 70.59%; forbidden violations 8.33%.

Losses of `hijo_de`, `mascota_de`, and `pareja_de` relations were observed,
along with false negations, a preference for stale information, and responses
that failed to abstain. These results justify the benchmark, but they must be
repeated on a frozen SHA before being used as a comparison.

## PC-5 longitudinal gate

PC-5 cannot be accepted until a reproducible run demonstrates:

1. learning as a candidate and authorized promotion;
2. recall after restart with provenance;
3. correction and exclusive retrieval of the current truth;
4. forgetting with verifiable deletion or invalidation of all derivatives;
5. non-disclosure to another person or to an unknown interlocutor;
6. a complete conversation over the real server/robot path.

The LLM response is presentation of evidence. The decision about which memory is
current, authorized, or deleted must remain deterministic.

## Run evidence

Each future report must be a versionable artifact, or linked from the plan, and
must include:

- date, branch, SHA, and `git status`;
- exact commands and results;
- effective models and Ollama availability;
- dataset and version;
- a per-case table, not just averages;
- false positives, disclosures, and residue after forgetting;
- limitations and any manual intervention.

A temporary report, a result without a reproducible SHA, or a run over a
mutable tree is kept as research, not as a closed gate.
