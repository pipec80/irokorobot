# Model candidates and the provider seam

> **Status:** research record, not a decision (written 2026-11-25 with Pipec). It feeds
> [roadmap P4.1](../roadmap/cognitive-roadmap.md#p41--model-provider-evaluation-second-local-model-optional-cloud-adr-0036)
> and [ADR 0036](../adr/0036-model-providers-local-first.md) (`Proposed`). Nothing here is
> executable: a candidate enters the code only through a `Ready` plan, and a cloud provider only
> after ADR 0036 is accepted. Figures from vendors and third-party blogs are leads, not
> measurements: every choice is measured on this project's own benches.

## 1. Pipec's intent

- A **test space of three slots per capability**: the official local model, an alternative
  local model, and a cloud option. One slot is chosen per capability at start; the others are
  not loaded.
- **Not a plugin system.** A small factory: when a better engine appears, swapping it must not
  take the pipeline apart.
- Priority: **hear (STT)** > see and read > speak naturally (TTS) > converse (LLM). The LLM only
  has to keep a conversational thread; facts come from the memory engine.
- The cloud slot exists to take load off the laptop and to learn whether a capability works at
  all (can a vision model see this object, read this paper) before blaming the hardware.

## 2. The constraint that orders everything: test on Windows, run on Linux

Pipec tests on a Windows 11 laptop (15.7 GiB RAM, NVIDIA MX450 with 2 GiB). The server later
moves to a Raspberry Pi or Jetson class board ([ADR 0035](../adr/0035-deployment-worlds.md)).
A candidate is useful only if its runtime works in both worlds. Laptop numbers rank and discard
candidates; the final choice is re-measured on the board (ADR 0035 decision 4).

| Runtime | Windows (tests) | Pi 5 (ARM, no CUDA) | Jetson (CUDA) | Reading |
|---|---|---|---|---|
| ONNX Runtime / sherpa-onnx | yes | yes | yes | The best bridge: Whisper, Parakeet, Piper, Kokoro, Supertonic, VAD, keyword spotting |
| llama.cpp / Ollama | yes | yes | yes | What text and vision already use |
| CTranslate2 (faster-whisper) | yes | yes, CPU | CUDA needs a source build | Fine today |
| PyTorch / Transformers | yes, heavy | slow | yes | Good for measuring, costly for production |
| NeMo | not listed | not practical | yes | Its models wait for the board or an ONNX / C++ port |

WSL2 or Docker on the laptop is not a way around it: 2 to 4 GB of RAM (ADR 0033, decision C).

### Windows or WSL2 / Docker on this laptop (checked 2026-11-25)

Read on the laptop, idle, with no Iroko process running: Intel i7-11390H (4 cores, 8 threads);
15.7 GB of RAM with 3.5 GB free and 1.95 GB already in Windows' memory compression; the
`docker-desktop` WSL2 machine running and holding about 735 MB (`vmmemWSL`) although Iroko does
not use Docker; an `Ubuntu-24.04` WSL2 distribution installed and stopped; `.wslconfig` caps WSL2
at 4 GB and 4 processors; the MX450 shows 0 MiB used (the display runs on the Intel Iris Xe).

- **WSL2 or Docker adds no resource.** The same 4 cores, the same 2 GiB GPU and the same RAM,
  now split with a virtual machine. CPU inference runs at about native speed inside WSL2 and CUDA
  works through the GPU paravirtualization, so neither is faster in a way that changes Plan 0089's
  numbers: the vision model still needs 1.9 GiB on a 2 GiB card with Ollama's 457 MiB floor.
- **Docker Desktop costs most:** its own WSL2 machine (already about 735 MB idle). If Linux is
  wanted, a WSL2 distribution with `uv` directly, never Docker Desktop.
- **The robot client stays on Windows** in any case: the microphone and the webcam inside WSL2
  need `usbipd-win` and WSLg audio. The server inside WSL2 would be reached through localhost.
- **Where Linux does help:** candidates that only run there (NeMo: Nemotron ASR, Magpie), and
  rehearsing the Linux deployment of the future board. The installed `Ubuntu-24.04` can be a
  laboratory for those benches only, kept stopped otherwise.
- **The real gains on this laptop are elsewhere** (to measure, none applied): Docker Desktop and
  other Claude sessions closed during hardware sittings; one Qwen3-VL model for every role;
  Ollama's own switches, never measured (`OLLAMA_MAX_LOADED_MODELS`, `OLLAMA_KEEP_ALIVE`,
  `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_FLASH_ATTENTION=1` with `OLLAMA_KV_CACHE_TYPE=q8_0`); the
  laptop plugged in with Windows' best-performance mode (CPU inference throttles on battery).
- **A second machine in the house** would be the cleanest relief: `OLLAMA_URL` already points
  anywhere on the LAN, with no code and no data leaving the house (ADR 0004 holds).

## 3. What the laptop measured (Plan 0089 bench)

From [the bench record](../evals/0089-vlm-bench.md):

- `qwen3-vl:2b-instruct` runs on the **CPU**: Ollama sees about 1.1 GiB of free VRAM and the
  model needs 1.9 GiB, so the multimodal projector is not offloaded.
- One image costs about **1099 prompt tokens** whatever its size, and **70 to 110 s** of prompt
  evaluation; a cold load adds 17 to 19 s.
- Ollama keeps **one model loaded at a time**: every switch between the vision model, the
  conversation model (`qwen2.5:3b`) and the consolidation model (`qwen3:4b-instruct-2507-q4_K_M`)
  evicts and reloads, 10 to 30 s.

Two consequences: the cost of vision is the number of image tokens on the CPU, not the model's
parameter count; and three language models that take turns are a cost by themselves.

**Why there are three language models:** history, not a measured choice. `qwen2.5:3b` is the
model the project started with; `qwen3-vl:2b` was added for vision only; the 4B was chosen for
extraction quality (September 2026 audit: recall 0.69, precision 0.75). Nobody measured
`qwen3-vl:2b` as the conversation or consolidation model.

## 4. Candidates by capability

### Hear (STT)

| Candidate | Spanish | Licence | Portable runtime | Keeps hotwords and confidence | Cost to try |
|---|---|---|---|---|---|
| faster-whisper `medium` (today) | 6.8 % WER on Pipec's voice (Plan 0069) | MIT | CTranslate2 | yes | — |
| **faster-whisper `large-v3-turbo`** | large family, strong in Spanish; no int8 Spanish figure found | MIT | the same | **yes, same code** | one `.env` line; int8 about 1.5 GB VRAM in an English benchmark |
| **Parakeet TDT 0.6B v3** | 3.45 % FLEURS (model card); 15 to 19 % in an informal YouTube test | CC-BY-4.0 | sherpa-onnx int8, about 640 MB, CPU, Windows and Pi | to confirm (sherpa-onnx has transducer hotwords) | new adapter |
| Nemotron 3.5 ASR Streaming 0.6B | 4.1 to 4.9 % FLEURS, es-US / es-ES | OpenMDW-1.1, commercial use stated | NeMo (Linux), NeMo-Speech.cpp GGUF, Transformers ≥ 5.13 | not documented | high on Windows |
| Qwen3-ASR 0.6B / 1.7B | MLS 7.2 % / 4.6 % (technical report table, to re-check) | Apache-2.0 | Transformers | context prompt, to confirm | heavy on CPU |

Notes:

- **Any STT change needs a speech corpus of Pipec's own voice again.** Plan 0069's instruments
  are in `scripts/`, but its private corpus was deleted at its close. No vendor figure speaks for
  Chilean Spanish.
- Whisper features the code relies on: the initial prompt, hotwords (the reply mode of Plan 0067),
  the per-clip confidence behind «No te entendí», the prompt-echo guard and the discarded
  `amara.org` credit (Plan 0069). An engine without them loses those behaviours or needs its own.
- The robot sends one complete WAV per turn (half-duplex), so a streaming model's latency
  advantage is not used.

### Speak (TTS)

| Candidate | Spanish | Licence | Runtime | Note |
|---|---|---|---|---|
| Piper `es_MX-ald-medium` (today) | yes | GPL-3.0 (`piper-tts` 1.8.0) | ONNX | Works; the baseline |
| **Kokoro 82M** | `lang_code='e'`, 3 voices | Apache-2.0; espeak-ng (GPL) for non-English | ONNX / sherpa-onnx | 24 kHz; no emotion control, only `speed` |
| **Supertonic 3** | 31 languages, no espeak | OpenRAIL-M (commercial use with use restrictions) | sherpa-onnx | Spanish quality unpublished |
| **Pocket TTS (Kyutai)** | Spanish since May 2026 | code MIT, weights CC-BY-4.0, some voices non-commercial | CPU first | Voice cloning: never a real person's voice without consent |
| Magpie TTS Multilingual (NVIDIA) | yes | NVIDIA Open Model License | NeMo | Waits for the board |
| Qwen3-TTS 0.6B | yes | Apache-2.0 | GPU-oriented | Heavy here |
| Chatterbox | multilingual | — | — | Listed in `CLAUDE.md` *Future — Do Not Implement* |
| XTTS-v2, F5-TTS | — | non-commercial weights | — | Refused |

`kokorottsai.com` is a third-party site (LensGo AI), not the project's; its claims contradict
the official repository.

A single sherpa-onnx adapter could load Kokoro, Supertonic (and a Piper voice) through one
code path, so the voices are compared by ear without three integrations. Its Windows wheel is to
be confirmed. Naturalness is judged by listening; no document backs it for Spanish.

### See (scene) and read (text, codes)

| Need | Candidate | Licence | Reading |
|---|---|---|---|
| Scene, today | `qwen3-vl:2b-instruct` (Ollama) | Apache-2.0 | 70 to 110 s per image on this laptop |
| Scene, lighter | SmolVLM2 (256M, 500M, 2.2B), LFM2-VL / LFM2.5-VL (450M, 1.6B), moondream2 | Apache-2.0; LFM licence to check | Far fewer image tokens: possibly an order of magnitude faster on the CPU (estimate, not measured); weaker in Spanish; llama.cpp, Ollama unconfirmed |
| Read printed text | PP-OCRv6 through RapidOCR (ONNX); GLM-OCR 0.9B | Apache-2.0; GLM to check | 0.2 to 2 s per image on a CPU in third-party benchmarks; ADR 0034 rejected a dedicated OCR "now", Plan 0090 decides it. PP-OCRv6 *medium* was measured on 2026-12-24 and not adopted ([bench](../evals/0090-ocr-medium-bench.md)) |
| Handwriting | any of the above | — | Hard for all: in a 2026 prescription test (English) no OCR reached 25 % exact match. Measured, never promised |
| QR and barcodes | zxing-cpp | Apache-2.0 | Deterministic, milliseconds, Windows and ARM; no model |
| Large multimodal | Nemotron 3.5 Bolt E4B, Gemma 4 E2B | — | Ollama tag about 7.9 GB / about 4.6 GB: do not fit this laptop; board candidates |

The shape that fits Pipec's use (a note to keep, a folder of papers, a bill): OCR for the text,
zxing for codes, the vision model only for the scene, and the conversation model only to explain
what was read (Plan 0090, option B).

### What one multimodal model can and cannot replace (2026-11-25)

A vision-language model is a language model with eyes: one model can converse, consolidate,
describe a scene and read text in an image. The Qwen3-VL technical report says its text ability
matches or beats the text-only Qwen3 backbones of similar size on most language benchmarks (its
same-size table is to be read in the report itself). So **conversation, consolidation and vision
can be one model**. It cannot replace:

| Model | Why it stays apart | Weight |
|---|---|---|
| Speech to text (Whisper) | Audio in; a language model does not hear. "Omni" models that hear and speak exist, but they are larger than this laptop and lose Whisper's hotwords and confidence | about 1 GB on the GPU |
| Speech synthesis (Piper) | Audio out | small, CPU |
| Embeddings (`granite-embedding:278m`) | A vector model; the stored vectors belong to it | small |
| Face (`buffalo_l`) and voice (ECAPA) identity | Biometric verifiers, not generators | small |

A dedicated OCR stays useful even with one multimodal model: about 1 s against 70 to 110 s per
image on this CPU, and it reports what is printed instead of completing words it cannot see.

### A fast detector before the vision model (YOLO class)

A detector does not replace the vision model; it can **triage the frame in well under a second**
so the slow model runs only when needed:

- a known object in view (cup, apple, ball, book, phone, scissors, a person) can be named at once
  from a closed Spanish label list, with no vision model;
- text in view (the OCR's own detection stage) leads to «¿quieres que lo lea?» and then the OCR;
- anything else goes to the vision model, as today.

Costs and limits: a nano detector is a few MB and some hundred MB of RAM on the CPU through ONNX;
its fixed classes (the 80 COCO ones) miss many household things (a pencil, a letter, a pill
box); it cannot tell handwriting from print. Licences: Ultralytics YOLO is AGPL-3.0 (refused,
ADR 0034); permissive options are RF-DETR Nano to Large (Apache-2.0; its Plus and XL parts are
PML 1.0), D-FINE (Apache-2.0, some checkpoints with Objects365 terms), YOLOX (Apache-2.0) and
the MediaPipe object detector (licence to check). It is also the natural first source of typed
object observations for P2.1 *World State*. Plan 0089 keeps it *Deferred* until its bench shows
the vision model falls short on objects; this triage reason (time, not accuracy) is a second
trigger for Pipec to weigh.

### Converse (LLM)

Same-family swaps are `.env` changes (`OLLAMA_MODEL`, `CONSOLIDATION_MODEL`, `VLM_MODEL`).
The first experiment is **one Qwen3-VL model for conversation, consolidation and vision**: it
removes the reloads of section 3, not the cost of an image. To measure: Spanish and tuteo
(`just eval-chat`), the memory extraction bench, the vision bench. If the 2B falls short in
conversation, the middle variant is one model for conversation and consolidation and the vision
model apart.

### The cloud slot is a development bridge (Pipec, 2026-11-25)

Pipec's decision: the cloud is **for development only**, a bridge to rest the laptop, never an
official runtime of the product. With it, Ollama need not even start: every language role
(conversation, background jobs, vision, embeddings) and, if wanted, speech to text and speech
synthesis go to hosted APIs, so the memory engine and the controller can be exercised fluently
while the laptop only runs the server's own logic.

What makes it safe and cheap (proposal, for the ADR 0036 amendment that will record it):

- **Never the real database.** The bridge runs only against a separate test database loaded from
  invented canaries (`docs/examples/seed-household.example.toml`), and refuses to start against
  the production database. Through the bridge the profile card, recalled memories, the turns and
  the memory jobs' inputs leave the house, so only invented data may be there. A hosted embedding
  model makes different vectors anyway (the embedding-model guard), another reason for a separate
  database.
- **Biometrics stay local.** Face and voice checks never go through the bridge.
- **Off by default and explicit.** One development profile setting, validated at start; a
  configuration error can never send data out (ADR 0036 decision 2).
- **Little code, through the same seams as section 5.** Ollama itself exposes an
  OpenAI-compatible chat endpoint and many providers speak the same shape, so one chat adapter
  (complete, streamed, with an image) can cover several of them; speech-to-text and synthesis
  APIs are small HTTP calls whose output is converted to the audio contract at the adapter's edge.
- **Out of the product.** Its dependencies, if any, go in an optional group; production
  configuration never selects it.

The first use needs none of this: the Plan 0089 bench photographs (invented canaries) against a
hosted vision model, a script outside the runtime path. ADR 0036's questions for real use (data
classes, consent, cost, audit, offline fallback) stay open, and with this decision they may never
need an answer.

### Plan 0090 already starts the reading slot

[Plan 0090](../plans/open/0090-reading-and-explaining-a-paper.md) (`Ready`, ADR 0041) benches two
or three OCR engines on the CPU against today's vision model (RapidOCR on the installed
`onnxruntime`, EasyOCR or docTR on the installed `torch`) and adds a `READING_ENGINE` switch whose
`vlm` value is today's behaviour. That switch is the first selector of section 5, for reading.

## 5. How ready the code is for a provider swap (audit of 2026-11-25)

### Where each model is touched

| Capability | Public seam | Callers | Engine-specific leaks | Tests that patch the seam |
|---|---|---|---|---|
| STT | `stt.transcribe(audio, *, extra_hotwords)`, `preload()`, `is_loaded()` | `pipeline._run_stt` (one caller); `main.lifespan`; `routers/system.ready` | `SHORT_REPLY_HOTWORDS` imported by `routers/transcribe.py`; `extra_hotwords` in the signature; `UnclearSpeechError` from Whisper's log-probability; about 15 `WHISPER_*` settings; `scripts/stt_bench*.py` use Whisper internals | about 16 files mention `server.stt`; integration tests use `monkeypatch.setattr(stt, "transcribe", …)` |
| TTS | `tts.synthesize(text) -> (audio_base64, duration_ms)`, `preload()`, `is_loaded()` | `pipeline._run_tts`, `streaming.py` (3 calls: offer, cue, plan), `streaming_render.synthesize_sentence`; `main`; `system.ready` | none outside `tts.py`: Piper, the 16 kHz resample and the tail silence are inside it | about 8 files; `monkeypatch.setattr(tts, "synthesize", …)` |
| LLM, conversation | `llm.generate_response`, `llm_streaming.generate_response_stream` | `text_turn.py`, `streaming.py`, `streaming_render.py` | prompt building and the provider call live in the same modules; the model name is read there | few |
| LLM, background | `llm_transport.ollama_chat` called directly | `memory/` candidate extraction, consolidation, conversation summary, pending naming, recall answer | each caller picks `settings.ollama_model` or `settings.consolidation_model` | few |
| Vision | `llm_transport.ollama_chat_measured` | `vision/describe.py`, `vision/read_text.py` | `settings.vlm_model` and five `VLM_*` options | `read_text` / `describe_image` faked in many tests |
| Embeddings | `llm_transport.ollama_embed` | recall and document index and search | **stored vectors belong to one model** (the embedding-model guard of Plan 0085): a swap is a re-index, not a setting | — |
| Composition | `AppResources` holds only `http_client` and the unlock service; models are module singletons with lazy load | `main.lifespan` preloads Whisper and Piper by name | `/ready` names `stt` and `tts` directly | — |

`llm_transport.py` is already the one module that talks to Ollama (Plan 0050): the natural seam
for any chat, vision or embedding backend.

### Readiness, in one line each

- **Another model of the same engine** (a Whisper size, a Piper voice, any Ollama model): ready
  today, a `.env` change.
- **Another TTS engine** (Kokoro, Supertonic): not ready, but the seam is the cleanest: one
  module, five calls, no leak.
- **Another STT engine** (Parakeet, Nemotron): not ready; Whisper's hotwords, confidence and
  guards leak into the route and the settings.
- **A cloud LLM or vision model**: the code seam is `llm_transport`; the gate is ADR 0036.
- **Another embedding model**: a re-index by design, never a hot swap.

### The smallest factory that fits (proposal, to be planned)

- Per capability, one small `typing.Protocol`: speech-to-text, speech synthesis, and chat
  (complete, streamed, measured with an image). Each adapter honours the audio contract at its
  own edge (WAV, 16 kHz, mono, int16): the resample and tail-silence helpers become shared.
- One selector setting per capability (`stt_provider`, `tts_provider`; `llm_provider` exists),
  validated at start, and **one composition function** in the lifespan that builds only the
  selected engines into `AppResources`; `/ready` asks the selected engines.
- `stt.py` and `tts.py` stay as **facades** with the same functions, delegating to the selected
  engine, so the five TTS calls, the STT caller and the tests that patch them do not change.
- Engine-specific features become optional: hotwords are a hint an engine may ignore, a
  confidence verdict only exists when the engine reports one, Whisper's guards stay in the
  Whisper adapter.
- Language models are chosen **by role** (conversation, background, vision, embedding) in one
  place, so a cloud conversation model never pulls the memory jobs out of the house.
- YAGNI: build each seam when its second implementation lands. The first one is TTS (Kokoro);
  no skeletons for engines nobody tries.

### Rough size

| Piece | Size | Gate |
|---|---|---|
| TTS seam + Kokoro (or a sherpa-onnx adapter) | small plan | none |
| One Qwen3-VL for everything | `.env` + benches | none |
| STT corpus again, then `large-v3-turbo` | small plan (instruments exist) | Pipec's recording sessions |
| STT seam + Parakeet | small to medium plan | the corpus |
| Cloud vision bench with canaries | small script | Pipec's go-ahead (no runtime path) |
| Development bridge (chat, vision, embeddings, STT, TTS through hosted APIs) | medium plan, after the seams | ADR 0036 amended for a development-only bridge |

## 6. Order of experiments (cheapest first)

1. One Qwen3-VL model for conversation, consolidation and vision (`.env`, existing benches).
2. Cloud vision bench with the invented photographs.
3. A new STT corpus of Pipec's voice, then `large-v3-turbo` (`.env`).
4. Plan 0090 (`Ready`): the OCR bench and the `READING_ENGINE` switch; zxing-cpp for codes waits
   for the file-ingestion threat model (Plan 0089 *Deferred*).
5. The TTS seam with Kokoro, Supertonic and Pocket TTS compared by ear.
6. A small vision model (SmolVLM2 or LFM2-VL) through llama.cpp, for scenes only.
7. Parakeet through sherpa-onnx against the same corpus.

Anything that only runs on Linux with CUDA (Nemotron ASR through NeMo, Magpie) waits for the
board.

## Sources

Primary: [Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR),
[Qwen3-ASR report](https://arxiv.org/html/2601.21337v1),
[Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3),
[sherpa-onnx NeMo transducers](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-transducer/nemo-transducer-models.html),
[Nemotron 3.5 ASR Streaming 0.6B](https://huggingface.co/nvidia/nemotron-3.5-asr-streaming-0.6b),
[NeMo-Speech.cpp](https://github.com/NVIDIA/NeMo-Speech.cpp),
[NVIDIA-NeMo/Speech](https://github.com/nvidia-nemo/speech),
[Kokoro](https://github.com/hexgrad/kokoro), [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M),
[Pocket TTS](https://github.com/kyutai-labs/pocket-tts),
[PP-OCRv6](https://arxiv.org/html/2606.13108v1),
[faster-whisper turbo benchmark](https://github.com/SYSTRAN/faster-whisper/issues/1030).
Secondary (leads only): [Nemotron 3.5 Bolt (Unsloth)](https://unsloth.ai/docs/models/nemotron-3.5-bolt),
[Bolt E4B memory (modelfit)](https://modelfit.io/blog/nvidia-nemotron-3-5-bolt-e4b-mac-memory-requirements/),
[local TTS licences (yaps)](https://www.yaps.ai/blog/best-local-tts-models),
[Ollama vision models (Serverman)](https://www.serverman.co.uk/ai/ollama/best-ollama-models-for-vision/),
[doctor handwriting OCR (DEV)](https://dev.to/kaniel_outis/how-well-can-ocr-read-doctor-handwriting-in-2026-54hn).
