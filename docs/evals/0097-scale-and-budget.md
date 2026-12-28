# Plan 0097 Task 14: years of memory and the laptop's budget

Two measurements on the laptop (Windows, i7-11390H, 15.7 GB, MX450 2 GB), with invented data.

## Verdicts and what was decided

- **Search after years: PASS** on the quiet run (run 2). p95 at 45,000 units is 241.3 ms (bench
  questions) and 271.2 ms (ordinary questions) against a limit of 300 ms; at 75,000 it is 341.9 and
  359.8 ms against 500 ms. 2 of 48 questions are lost against the small base, which is the limit.
  No cap for episodes is needed (the number ADR 0032 was waiting for).
- **Run 1 failed by little** (p95 300.6 ms at 45,000 on the bench questions, 536.1 ms at 75,000 on
  the ordinary ones) while other work was running on the laptop. It is kept below; run 2, with
  nothing else running, gives the verdict.
- **Server budget:** peaks of about 0.9 GB for the server and 2.5 GB for Ollama. `/health` always
  answered, but once took 2.54 s with eight turns at once (its promise is under 2 s). The model
  answered every turn only up to two at a time. `UVICORN_LIMIT_CONCURRENCY` goes from 100 to **8** (twice two,
  never under 8). An existing `.env` that sets the old value keeps it until edited.
- **`/health` can say `ollama: down` while Ollama is only busy.** While the model was generating,
  Ollama often took longer to list its models than the 1 s `/health` waits for it (its log shows
  those calls cancelled). Seen here, not changed here.
- **A turn is slow.** One turn alone took 37.6 s, 30 s of it in the model (75 s for the unmeasured
  first one). With Whisper `medium` on the 2 GB GPU, Ollama put 5 of the model's 37 layers on the
  GPU and generated 1.5 to 3 tokens per second; the prompt was 915 tokens. The server's own logs of
  earlier days show a median of 9 to 20 s for the model. Why this day was slower was not
  investigated, and nothing here was changed to repair it. The times per stage and the earlier days come from the server's
  log; the layers, the speed and the prompt size from Ollama's log. Neither is in the tables below.

## Search after years, run 2 (quiet laptop, gives the verdict)

Run on 2026-12-28 16:46 UTC with `just scale-bench`, on a temporary database.

- code_commit: c8613003a758e05b30e889bfb2935904fdff552a
- schema_version: 27
- sqlite_version: 3.49.1
- sqlite_vec_version: v0.1.9
- model_digests: {'granite-embedding:278m': '1a37926bf842899cbf90583e3932f3820548716d9d07661ba622199ffe95c552'}
- embedding model: granite-embedding:278m; gate: 0.43 (vector), 0.464 (words); occurred time on, as the delivered robot searches

The small base is the 57 units of `recall_bench_v1.yaml`; the rest are invented turns (2000 sentences embedded once, reused with seeded noise 0.05, seed 97), about 40 a day.

Verdict: PASS

| Units | Found | Lost against the small base | Intruders | File MB | Backup s |
|---|---|---|---|---|---|
| 57 | 29 of 48 | 0 | 8 | 3.9 | 0.1 |
| 15000 | 27 of 48 | 2 | 11 | 55.9 | 1.1 |
| 45000 | 27 of 48 | 2 | 11 | 163.4 | 3.5 |
| 75000 | 27 of 48 | 2 | 11 | 274.1 | 6.2 |

| Units | Cold first search ms | Bench p50 ms | Bench p95 ms | Ordinary p50 ms | Ordinary p95 ms | Units named by a bench question | Units named by an ordinary one |
|---|---|---|---|---|---|---|---|
| 57 | 44.7 | 24.2 | 38.5 | 24.5 | 28.2 | 1 | 0 |
| 15000 | 382.9 | 92.6 | 122.3 | 125.1 | 152.5 | 1 | 291 |
| 45000 | 488.8 | 215.0 | 241.3 | 246.5 | 271.2 | 1 | 894 |
| 75000 | 563.9 | 316.9 | 341.9 | 345.9 | 359.8 | 1 | 1489 |

- 15000 units, lost m8: of its 20 nearest places, 20 held filler; 4 different sentences among all of them.
- 15000 units, lost c1: of its 20 nearest places, 20 held filler; 3 different sentences among all of them.
- 45000 units, lost m8: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 45000 units, lost c1: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 75000 units, lost m8: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 75000 units, lost c1: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.

- **Copies:** the filler repeats 2000 sentences; copies of each sentence: 7 at 15000, 22 at 45000, 37 at 75000 units, against the 20 nearest places a search takes (k). The number of different meanings does not grow with the years, only their copies; real years of talk would hold more meanings and fewer copies of each.
- **Found:** of the 48 questions, those with every expected unit among the three hits, and those that expect none and got none. The production gate.
- **Lost:** questions found at the small base and not at this size.
- **Intruders:** questions with at least one hit they did not expect.
- **p50 and p95:** `search_recall`, the question's embedding included, 3 times each question. The bench's questions that search by words alone are not timed. The p95 limits are judged on both sets.
- **Ordinary questions:** 12 questions about words the filler does use; they are only timed. The last two columns are the word overlap: the median number of units a question's words name.
- **Cold first search:** one search right after the database is reopened; the model is loaded and the system's file cache is warm.
- **Backup:** the product's own snapshot (online copy, biometrics stripped, `VACUUM`, check) without restic and without a password: restic's own time is not in it.
- **File:** the recall units with their records, word index and vectors. No raw turns, episodes, facts or documents.

## Search after years, run 1 (other work running)

Run on 2026-12-25 20:59 UTC with `just scale-bench`, on a temporary database.

- code_commit: 985bd4f2bec031bad1ec53c954f457616ff4a537
- schema_version: 27
- sqlite_version: 3.49.1
- sqlite_vec_version: v0.1.9
- model_digests: {'granite-embedding:278m': '1a37926bf842899cbf90583e3932f3820548716d9d07661ba622199ffe95c552'}
- embedding model: granite-embedding:278m; gate: 0.43 (vector), 0.464 (words); occurred time on, as the delivered robot searches

The small base is the 57 units of `recall_bench_v1.yaml`; the rest are invented turns (2000 sentences embedded once, reused with seeded noise 0.05, seed 97), about 40 a day.

Verdict: FAIL: 45000 units: p95 of the bench questions 300.6 ms (at most 300); 75000 units: p95 of the ordinary questions 536.1 ms (at most 500)

| Units | Found | Lost against the small base | Intruders | File MB | Backup s |
|---|---|---|---|---|---|
| 57 | 29 of 48 | 0 | 8 | 3.9 | 0.1 |
| 15000 | 27 of 48 | 2 | 11 | 55.9 | 1.2 |
| 45000 | 27 of 48 | 2 | 11 | 163.4 | 3.3 |
| 75000 | 27 of 48 | 2 | 11 | 274.1 | 4.7 |

| Units | Cold first search ms | Bench p50 ms | Bench p95 ms | Ordinary p50 ms | Ordinary p95 ms | Units named by a bench question | Units named by an ordinary one |
|---|---|---|---|---|---|---|---|
| 57 | 56.1 | 36.1 | 62.2 | 36.1 | 44.6 | 1 | 0 |
| 15000 | 1140.5 | 110.1 | 178.4 | 146.7 | 204.2 | 1 | 291 |
| 45000 | 1611.9 | 211.1 | 300.6 | 232.9 | 278.5 | 1 | 894 |
| 75000 | 1974.2 | 299.8 | 412.6 | 327.0 | 536.1 | 1 | 1489 |

- 15000 units, lost m8: of its 20 nearest places, 20 held filler; 4 different sentences among all of them.
- 15000 units, lost c1: of its 20 nearest places, 20 held filler; 3 different sentences among all of them.
- 45000 units, lost m8: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 45000 units, lost c1: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 75000 units, lost m8: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.
- 75000 units, lost c1: of its 20 nearest places, 20 held filler; 1 different sentences among all of them.

- **Copies:** the filler repeats 2000 sentences; copies of each sentence: 7 at 15000, 22 at 45000, 37 at 75000 units, against the 20 nearest places a search takes (k). The number of different meanings does not grow with the years, only their copies; real years of talk would hold more meanings and fewer copies of each.
- **Found:** of the 48 questions, those with every expected unit among the three hits, and those that expect none and got none. The production gate.
- **Lost:** questions found at the small base and not at this size.
- **Intruders:** questions with at least one hit they did not expect.
- **p50 and p95:** `search_recall`, the question's embedding included, 3 times each question. The bench's questions that search by words alone are not timed. The p95 limits are judged on both sets.
- **Ordinary questions:** 12 questions about words the filler does use; they are only timed. The last two columns are the word overlap: the median number of units a question's words name.
- **Cold first search:** one search right after the database is reopened; the model is loaded and the system's file cache is warm.
- **Backup:** the product's own snapshot (online copy, biometrics stripped, `VACUUM`, check) without restic and without a password: restic's own time is not in it.
- **File:** the recall units with their records, word index and vectors. No raw turns, episodes, facts or documents.

## Server budget

Run on 2026-12-28 17:34 UTC with `just server-budget`, against a server somebody else started. The scratch database given with `--scratch-db` was outside the data folder and open (a `-wal` beside it); this script cannot tell that the server at `--pid` is the one that has it.

- code_commit: 4c4fc1b2be4ff4b316471db9aad312332a2c6296
- LLM: qwen2.5:3b; STT: medium; logical processors: 8

One invented ordinary question, spoken by the product's synthesizer (3.2 s, WAV 16000 Hz mono int16), posted to `POST /transcribe` with no frame after one unmeasured turn; `/health` read once a second.

| At once | Turns ended | Statuses | p50 s | p95 s | Slowest /health s | /health missed | Server peak MB | Ollama peak MB | Server CPU % | Ollama CPU % |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 1 of 1 | 200: 1 | 37.6 | 37.6 | 1.19 | 0 | 882 | 2489 | 7 | 37 |
| 2 | 2 of 2 | 200: 2 | 67.5 | 87.5 | 1.61 | 0 | 884 | 2489 | 6 | 37 |
| 4 | 2 of 4 | 200: 2, 200 fallback: 2 | 65.1 | 88.0 | 1.34 | 0 | 677 | 2090 | 7 | 40 |
| 8 | 2 of 8 | 200: 2, 200 fallback: 6 | 71.9 | 115.7 | 2.54 | 0 | 783 | 1856 | 9 | 35 |

Recommended UVICORN_LIMIT_CONCURRENCY: 8 (twice the largest number at a time up to which every turn got the model's answer and /health answered within 2 s, stopping at the first level that failed; never under 8). Configured here: 100.

- **Turns ended, p50 and p95:** only turns the model answered.
- **200 fallback, 200 unclear:** HTTP 200 with the server's apology, or with its request to say it again: the model did not answer, so the turn did not end.
- **Memory:** working set, summed over the server's process tree; Ollama's is every `ollama*` and `llama-server` process (any other `llama-server` on the machine would be counted too).
- **CPU:** share of the whole machine, between the samples around each level.
