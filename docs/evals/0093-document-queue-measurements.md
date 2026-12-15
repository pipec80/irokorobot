# Plan 0093 — the document queue's measurements (Task 14)

> **Status:** Recorded 2026-12-15 on the development laptop, Pipec not rehearsing. Counts and times
> only: every file, page and recording below is an invented canary (generated PDFs, noise or
> Piper-spoken sentences); no household data and no real file name appear. The measuring scripts
> live in the ignored `.superpowers/sdd/0093/measure/`; nothing was run against `data/`.

## Setup

- **Machine:** Windows 11, i7-11390H, 15.7 GiB of RAM, MX450 2 GiB. **Its free memory is not
  stable**: with nothing of this plan running it fell from 1232 to 430 MB in thirty seconds, with
  `vmmemWSL` (about 4 GB), Docker Desktop and Defender resident. Every memory-dependent number below
  must be read with that in mind (measurement 3).
- **Code:** branch `feat/0093-document-loading-queue` at `0b2509b5`; Python 3.12.11, `.venv` as
  locked (no `uv sync`, no new dependency).
- **Models (from the settings):** Whisper `medium` on CUDA (`int8_float16`, beam 5); Piper
  `es_MX-ald-medium`; Ollama 0.40.21 with `qwen2.5:3b` for the turn and
  `qwen3:4b-instruct-2507-q4_K_M` for the diary; OCR RapidOCR on the CPU (`READING_ENGINE=rapidocr`).
- **Defaults under test (D-8):** quiet 120 s, pause 5 s, batch 10 pages or 5 minutes, free-memory
  floor 2500 MB, unit deadline 30 s (`DOCUMENT_UNIT_STALL_S`), child memory cap 1500 MB.
- Measurements 1, 2 and the first run of 3 ran with Ollama off; the second run of 3, and 4 and 5,
  with Ollama up and no model loaded; 7 to 9 with it in use. Nothing else of ours ran at the same
  time as any of them.

## 1. The child's time to die after a turn starts

**Method.** The real chain: `idle_gate.request_started()` sets the gate's `busy` event, the worker's
`_cancel_on_request` sets the batch's cancel event, `document_range.read_range` (or
`read_recording_range`) kills the child. Timed from `request_started()` to (a) `read_range` returning
(the worker's view; the child is waited for inside) and (b) every process of the child's tree gone
(the OS's view: the venv launcher has a child of its own, so the tree is two processes). The scanned
canary is a 12-page, 200 DPI A4 PDF (real render and real OCR); the media canary a 12-minute 16 kHz
mono int16 WAV (the decoding child only; Whisper is measurement 5).

| Path and moment of the preemption | n (child alive at the cancel) | `read_range` returns, ms p50 / p95 / max | Whole tree gone, ms p50 / p95 / max |
|---|---:|---|---|
| Scanned PDF, 0.05 to 1.5 s after the first page was handed over | 12 of 12 | 5.5 / 7.9 / 7.9 | 49.5 / 64.7 / 64.7 |
| Scanned PDF, 0.5 to 5 s after the child started (import, OCR load, render) | 6 of 6 | 4.5 / 4.9 / 4.9 | 18.2 / 33.8 / 33.8 |
| Recording decode, 0.02 to 0.6 s after the child started | 24 of 24 | 3.3 / 4.6 / 4.8 | 18.4 / 19.7 / 24.1 |

A first media run with later cancel times found the child already finished in 3 of 12 (the decode
of five minutes takes under a second); the 9 that were alive gave 17.0 ms p50 and 19.6 ms max for the
tree. Every run returned `cancelled` with the units already handed over kept; no process outlived
its batch.

**For D-8:** a turn that arrives mid-batch costs the child's death, **under 8 ms to the worker and
under 65 ms to the operating system**, whatever the batch size; the batch size only decides how much
reading is thrown away (the unfinished pages and the child's start, 8 s of OCR load on an idle
laptop).

## 2. The event loop under a batch

**Method.** The real worker (`document_queue.run_tick`, real temporary database, real `read_range`,
the real child and OCR; only the inbox's intake is mocked) reads one heavy batch of ten scanned
canary pages inside the process while a client sends a cheap request every 40 ms through the real
ASGI app (`httpx.ASGITransport`, no lifespan, no model): alternately `GET /health` (a probe path, not
counted by the gate) and a counted 404 (through the whole middleware stack). A ticker task sleeping
5 ms records the longest event-loop gap. The queue's own gate is a private one, so the requests never
cancel the batch: this is the queue's cost to a request, not the preemption (measurement 1). The app
logged every request at INFO to the console during both runs.

| | Queue idle | Heavy batch reading |
|---|---:|---:|
| Duration | 19.2 s | 27.7 s (the batch: 10 of 10 pages staged, job `read`) |
| Requests | 600 | 841 |
| Latency p50 / p95 / max, ms | 2.0 / 2.7 / 35.6 | 3.3 / 5.1 / 11.6 |
| `/health` p50 / p95 / max, ms | 2.0 / 2.6 / 35.6 | 3.3 / 5.3 / 11.6 |
| Counted 404 p50 / p95 / max, ms | 1.9 / 2.7 / 30.8 | 3.3 / 5.0 / 7.3 |
| Longest event-loop gap (ticker 5 ms), ms | 35.6 | 31.4 |
| Loop gap p99, ms | 16.2 | 16.3 |

The queue's cost to a request is **+1.4 ms at p50 and +2.4 ms at p95**; the longest gap is the same
with or without a batch (the 35.6 ms of the idle run is its first requests, which paid the app's
first-use costs). Reading does not hold the loop.

## 3. Free memory at the start of a batch

**Method.** The real worker read heavy batches of ten scanned canary pages of a 50-page canary
(floor set to 1 MB so the batches ran whatever the reading). At each batch start the worker's own
call to `available_ram_mb()` (the value `DOCUMENT_QUEUE_MIN_FREE_MB` is compared with) was recorded;
during each batch the process tree below ours was sampled every 25 ms for its peak working set and
peak committed memory, and the machine for its lowest free memory. Two runs, the second after the
machine's free memory had fallen.

| Run | Batch | Free at start, MB | Lowest free during, MB | Child peak working set, MB | Child peak commit, MB | Seconds | Job after |
|---|---:|---:|---:|---:|---:|---:|---|
| 1 | 1 | 4285 | 3619 | 685 | 879 | 29.3 | reading, 10 of 50 |
| 1 | 2 | 4311 | 2116 | 684 | 878 | 64.6 | reading, 13 |
| 1 | 3 | 2926 | 1271 | 159 | 360 | 34.0 | reading, 13 (no progress) |
| 1 | 4 | 1368 | 445 | 94 | 298 | 46.2 | ended (refused) |
| 1 | 5 | 954 | 952 | 0 | 0 | 0.1 | none left to read |
| 2 | 1 | 789 | 773 | 684 | 879 | 67.0 | reading, 10 |
| 2 | 2 | 2139 | 1385 | 473 | 671 | 31.5 | reading, 10, one failure |
| 2 | 3 | 1846 | 472 | 156 | 356 | 40.3 | reading, 10, two failures |
| 2 | 4 | 933 | 820 | 30 | 21 | 30.6 | refused (the unit's deadline) |

- **The default floor of 2500 MB was met at 3 of the 9 starts** (4285, 4311, 2926); the readings
  ranged from 789 to 4311 MB inside forty minutes, and the machine's free memory also fell by
  itself by 800 MB in thirty seconds with nothing of ours running (see Setup). With Ollama's
  `qwen2.5:3b` loaded (2.3 GB) the margin is smaller still.
- **The child's own need is small and bounded:** peak working set 685 MB, peak commit 879 MB, under
  its 1500 MB cap in every batch.
- **What happens below the floor, if it is not honoured (it was disabled here):** a batch that
  starts with under about 2 GB free, or that sees the machine fall under about 1.4 GB, has the
  child's first unit (its start, the OCR load and a page) run past the 30 s unit deadline
  (`unit_failed`); three in a row at the same unit refuse the job (runs 1 and 2). At 4.3 GB free a
  whole batch took 29 s; at 0.8 GB, 67 s.

**For D-8:** the floor does its job (the readings that fail are all below it, plus the 2926 one that
fell to 1271 during the batch), and nothing in these numbers supports lowering it: starts of 2139 and
2926 MB still failed when the machine's other tenants took the memory. On this laptop with WSL and
Docker resident, the queue will often wait. Keep 2500; Task 15 should log how often the floor holds
the queue.

## 4. The near-duplicate threshold

**Method.** The score of `document_report` (`NEAR_DUPLICATE_AT = 0.8` over `SHINGLE_WORDS = 4`-word
shingles, Jaccard) on the canaries of `tests/unit/test_document_report.py`.

| Pair | Score | Flagged at 0.8 |
|---|---:|---|
| Identical | 1.000 | yes |
| One sentence replaced (of 40) | 0.968 | yes |
| Two edits | 0.937 | yes |
| A new sentence appended (41 against 40) | 0.969 | yes |
| 5 sentences replaced (of 40) | 0.850 | yes |
| 10 sentences replaced (of 40) | 0.720 | no (a quarter of the text is new) |
| Template plus other findings | 0.445 | no |
| Unrelated | 0.181 | no |

The constant separates them with room on both sides: everything the owner would call the same
document scores 0.850 or more, a shared template with other findings 0.445, unrelated texts 0.181;
**0.8 sits in the empty band between 0.720 and 0.850.** Kept.

## 5. A voice turn waiting behind a Whisper window

**Method.** `stt.transcribe_recording_window` (the queue's transcriber) on a generated one-minute
canary window: invented sentences spoken by the server's own Piper voice, 16 kHz mono int16, the
largest window the queue hears. Whisper `medium`, CUDA, `int8_float16`, HF cache offline (the model
was cached). A live utterance (`stt.transcribe`, a 4.2 s Piper sentence) is timed alone and then sent
one second into a running window, which is what a turn that arrives mid-window meets. n = 5 each.

| | p50 | max |
|---|---:|---:|
| Model load (once) | 27.7 s | |
| Window of 60 s alone (first call 29.4 s) | 26.4 s | 36.0 s |
| Utterance of 4.2 s alone | 3.9 s | 4.3 s |
| The same utterance sent one second into a window | **9.3 s** | **25.7 s** |
| The window itself, with the utterance inside it | 53.9 s | 63.8 s |

`stt._executor` has two workers, so the utterance is not queued behind the window: it runs beside it
on the same model and the same MX450 and both slow down. The window cannot be interrupted (it is one
thread running one decode; the queue drops its text afterwards if a turn began). **A turn that
arrives while a window is being heard pays up to 25.7 s more for its speech-to-text, at p50 5.4 s
more**, and the window takes twice as long.

## 6. The starting values of D-8, from 1 to 5

| Value | Verdict | Why |
|---|---|---|
| Batch of 10 pages | **keep** | A turn costs the child's death (under 65 ms), and the loop pays +1.4 ms p50 / +2.4 ms p95 during a batch. A smaller batch would not change either number, only how much of the OCR start is repeated. |
| Pause of 5 s | **keep** | The loop is not held by a batch; the pause only spaces them. |
| Batch of 5 minutes | **keep, but the minute is the unit that hurts** | The wait a turn meets is one *window* (60 s of audio: 26 to 36 s alone, up to +25.7 s to the turn's own STT), not the batch, which is only checked between windows. Recommend, not done: a window of 15 to 20 s would bound that wait to about a third; a recording is the heavy lane and is read only inside the night window or with `--now`, which already makes the encounter rare. |
| Free-memory floor 2500 MB | **keep** | See 3: it is the one value this laptop's other tenants decide. |
| Quiet 120 s | **keep** | Gated, a backlog of three diary segments and a turn at once: 15.5 s, no diary call begun inside the quiet period (the first came 126.7 s after the turn); without the gate, 83.1 s (section 9). |
| Unit deadline 30 s | **note** | It counts the child's start and the OCR load into the first unit of every batch; under load (free memory below 2 GB, or Ollama and Whisper resident) that first unit exceeded it and, three times, refused a good file. Out of scope here; see the notes. |

## 7. The D-29 probe: does Ollama stop when its client hangs up

**Method.** `scripts/ollama_cancel_probe.py` as written, three runs, Ollama 0.40.21 up and idle,
model `qwen3:4b-instruct-2507-q4_K_M` (the diary's). A long generation (4000 tokens allowed) is
started, a short one is sent 0.2 s later, the long one is cancelled (its connection closed) 2 s after
it began, and a short one is sent at once.

| Run | Baseline short call, ms | Short call while the long one was connected | Short call right after the hang-up, ms | Long call still generating at the hang-up | Valid, conclusive |
|---:|---:|---|---:|---|---|
| 1 | 1716 | did not answer before the hang-up | 2192 (+476) | yes (2.00 s) | yes, yes |
| 2 | 1069 | did not answer before the hang-up | 1578 (+509) | yes (2.02 s) | yes, yes |
| 3 | 1092 | did not answer before the hang-up | 1532 (+440) | yes (2.01 s) | yes, yes |

All three lines: `measurement_valid`, `parallel_check_conclusive` and `served_at_once` true,
`parallel_serving` false. **Ollama stops generating when its client goes away** (the next request is
served within half a second of the baseline) **and does not serve a second request while a call is
connected** (a turn would wait behind it). By the probe's own rule (valid, served at once,
conclusive, not parallel) **the cancel of an in-flight background call is worth building**:
section 9 shows what a turn pays without it.

## 8. Turn latency with the real models

**Method.** The real app with its real lifespan (`app.router.lifespan_context`) in one process,
through `httpx.ASGITransport`: Whisper `medium` on CUDA, Piper, Ollama's `qwen2.5:3b`, the document
queue worker started by the lifespan, a temporary database and documents folder (never `data/`). The
turn is a **full `POST /transcribe`** with a Piper-spoken canary sentence of 4.2 s (STT, the
controller and the LLM, TTS), so it is the whole voice turn and not the cheaper `/chat`. Two
warm-up turns first (the models load). Three conditions **interleaved**, fifteen rounds of
idle, light batch, heavy batch, so that the machine's drift falls on the three alike (n = 15 each):

- **idle:** the queue running with no job.
- **light batch:** a 300-page typed canary PDF is queued; the turn is sent 0.4 s after a batch began
  reading (the child alive in 14 of 15; all 15 batches were logged `preempted`).
- **heavy batch:** a 100-page scanned canary PDF in the heavy lane; the turn is sent 6 s after a
  batch began (the child alive and loading or reading the OCR in 15 of 15; all 15 `preempted`).
  The batch is not waited into its first page: on this loaded laptop the child's start and the OCR
  load run past the 30 s unit deadline (see the notes), and a first attempt that waited for a staged
  page had a job refused by it.

To keep a sample short (the mechanism is the same) the quiet period, the poll and the pause were
shortened to 6, 1 and 1 s, and the conversation record was off so that no open record held the
queue back for 180 s after each turn and no diary call competed for Ollama. Face and speaker
authentication are on as configured but no frame is sent and no owner is enrolled: the actor is the
unknown one.

| | Idle | Light batch | Heavy batch |
|---|---:|---:|---:|
| Whole turn, s: p50 / p95 / max | 27.3 / 49.1 / 49.1 | 26.7 / 62.1 / 62.1 | 20.9 / 51.7 / 51.7 |
| Speech to text, s | 5.9 / 9.2 / 9.2 | 4.8 / 21.7 / 21.7 | 4.8 / 10.5 / 10.5 |
| The model's answer, s | 19.6 / 31.6 / 31.6 | 17.2 / 34.9 / 34.9 | 15.2 / 35.8 / 35.8 |
| Speech out, s | 1.4 / 10.7 / 10.7 | 1.5 / 14.4 / 14.4 | 1.1 / 6.5 / 6.5 |

(With n = 15 the 95th percentile is the maximum.) Paired against the idle turn of the same round:

| Difference to idle | Whole turn, median | Speech to text, median | Turns slower than the idle one of their round |
|---|---:|---:|---:|
| Light batch | -0.3 s | +0.04 s | 7 of 15 |
| Heavy batch | -1.5 s | +0.19 s | 7 of 15 |

**Reading.** The noise of this laptop (the 3B model runs on the CPU while Whisper holds the GPU
and the free memory moves by gigabytes, and the same sentence took 8 to 35 s of model time) is two
orders of magnitude above the queue's cost. A turn that arrives while a batch is reading shows **no
measurable slowdown**: the paired differences are a coin flip (7 of 15 each way) with medians of
-0.3 and -1.5 s. The queue's own part of a turn is the child's death, under 65 ms (section 1), and
the loop's +1.4 ms (section 2), both below what these 45 turns can resolve. The bound the plan
sets, the baseline plus the preemption time, **holds as far as this laptop can show it**; the time of
a turn itself is the model's.

## 9. The first turn after a start with a diary backlog

**Method.** A temporary database holds a canary backlog: three closed, eligible conversation
segments of eight turns each, waiting for the diary (`episode_status = pending`). The real app is
started in-process through its real lifespan (conversation record on, as configured; the job's tick
every 10 s to see its decisions; the default 120 s quiet period; the queue off) and a full
`POST /transcribe` turn is sent the moment the lifespan is ready. Every call to Ollama is timed by
wrapping `httpx.AsyncClient.send` on its port (path and model only). **Gated** is the code as it is.
**Ungated** is an emulation of the code before Task 3 (the conversation job's gate replaced by one
that is always idle); the old commit itself was not checked out.

| | Gated (this branch) | Ungated (emulating before Task 3) |
|---|---:|---:|
| First turn, sent at once | **15.5 s** (STT 6.8, model 7.9, TTS 0.6) | **83.1 s** (STT 5.4, model 76.8, TTS 0.8) |
| Diary model calls begun before the turn ended | **0** | 2 (the first 9.1 s before the app was ready) |
| First diary call after the turn | 126.7 s after the turn ended (120 s of quiet plus the job's 10 s tick) | at once |
| One diary episode (the backlog's first) | 47.2 s | 56.6 s and 61.9 s |

The gated job logged `skipped busy` while the turn was in flight and `skipped quiet` at every tick
of the quiet period (twelve lines seen before the first call): **the diary did not start a model call
within the quiet period.** The 83.1 s of the ungated run is the turn waiting behind the diary's call
(its model time 76.8 s against 7.9 s), which is the 143 s of the 0092 sitting (there with a larger
backlog and cold models).

**A turn that meets a diary call already running** (gated, a second turn sent 2 s after the first
diary call began): **85.4 s**, of which the model's part is 81.6 s; the diary's call ended 45.2 s
after the turn was sent, and Ollama then served the turn. The gate prevents a call from starting
while a turn is in flight or fresh; it does not shorten one already running, which is what the D-29
cancel (section 7) would do.

## Out of scope, noted

1. **The unit deadline against a start under load.** `DOCUMENT_UNIT_STALL_S` (30 s) runs from the
   child's start to its first page, so it includes the interpreter's start and the OCR load (8 s on
   an idle laptop). With Whisper and Ollama resident and under 2 GB free, that first unit took
   longer, and the worker counted `unit_failed` at the same unit three times and refused a file
   that is fine (measurement 3, run 2; a first attempt of measurement 8). The free-memory floor
   hides it only while it holds. **Fixed after these runs (Pipec's ruling, 2026-12-15):** until the
   child reports its first unit read, each window is longer by `DOCUMENT_CHILD_START_S` (60 s);
   from then on the unit window is the 30 s of before. The figures above were taken before the fix.
2. **The D-29 cancel is warranted** by sections 7 and 9 (Task 3's own rule: adopt it only if Ollama
   stops generating on a hang-up, and it does); the gate alone leaves a turn that meets a running
   diary call waiting for it (85 s here).
3. **A Whisper window cannot be interrupted** and a turn that meets one pays up to 25.7 s more of
   speech-to-text (section 5); a shorter window is the lever, and it is one constant
   (`document_media._WINDOW_S`).
4. **This laptop's free memory** belongs to its other tenants (the WSL VM, Docker Desktop). The
   2500 MB floor will hold the queue often unless they are quiet; Task 15 should count how often.
5. **Measurement 2's** first requests of an idle run paid 35 ms for the app's first use; that figure
   is not the queue's.
6. The `.superpowers/sdd/0093/measure/work/` scratch folder holds the canary PDFs, WAV, temporary
   databases and logs of these runs; none is tracked.

## Not measured here

- The turn with the **verified owner** (face and voice evidence, the profile card, the memory
  recall): the turns above are the unknown actor's, with the record off.
- A **real recording** read end to end through the queue with Whisper (only the window's time and the
  decode child's death were measured), and a diary backlog the size of the real one.
- The **120 s quiet period** between samples (shortened to 6 s) and the 180 s open-record rule of
  the worker; they are Task 15's, with Pipec talking to the robot.
