# Plan 0094 — hardware acceptance (Task 8)

> **Status:** **Partial** (2026-12-24). Steps 1, 2 and 4 passed; step 2 on its repeat of
> 2026-12-24. Step 3 is still to run, with the other checks that need Pipec. Outcomes, times and
> counts only: no read text, no file name or title of Pipec's.

## Setup

- The development laptop (Windows 11, 15.7 GiB of RAM, MX450 2 GiB), branch
  `fix/0094-document-adjustments`, the code before Tasks 10 and 11. The server and the robot run by
  Pipec, the queue on; the `docs` commands under his PIN.
- A backup of the real database before the sitting (`data/backups/pre-0094-…`). Schema version 27,
  unchanged by this plan.

## Steps

| # | What was run | Expected | Outcome |
|---|---|---|---|
| 1 | The original 87-page manual, with its 92 link annotations, dropped in `inbox/normal/` | read, reviewed, stored | **Pass.** 87 of 87 pages in the light lane in under a minute, 0 failures; Plan 0093 refused the same file in 0.25 s. 149 sections, approved and stored |
| 2 | «Según mi documentación, ¿qué es un relé?» and a second question about the manual | the document answers, no model | **Pass on the repeat (2026-12-24).** The definition was read from the manual, and so was the one of a second term, both with no model. On 2026-12-23 the first question got a wiring instruction instead; Task 11 was added for it |
| 3 | A stored voice note offered by `docs review --rereads`, approved, then asked about | a passage is read; no PDF offered | **Not run yet.** The server queued the re-read of the note by itself (heavy lane) |
| 4 | The minutes until every section of the manual has a vector | 5 minutes of idle at most | **Pass.** 149 of 149 in 42.3 s, one tick, 80 s after the store. In Plan 0093, 105 sections needed about 40 minutes |

## Findings of the sitting

| # | Finding | Where it went |
|---|---|---|
| G-1 | A copy of the manual re-saved through a printer failed units and was cancelled: the laptop had little free memory and the child little CPU | A known limit: the units are retried, and the read is meant for a laptop with memory free |
| G-2 | A web address printed in a document would be read aloud character by character. No link is ever opened: a probe of the parser on the manual saw no connection and no process started | **Task 10:** an address is said as «un enlace» |
| G-3 | A definition question got a passage that only names the term | **Task 11:** a sentence that defines the term goes first |
| G-4 | A greeting took 219.7 s and a document question 99.7 s. 27.9 GB were committed on 16 GB of RAM; after closing Docker and Chrome, 14.5 GB | Likely paging, not proven. On the repeat, with Docker closed, the first greeting took 28.5 s and the document questions 14.3 s and 7.1 s |
| G-5 | A short «Si» does not approve a review; only the exact «SI» does | **Kept on purpose** (Pipec, 2026-12-23) |

## The repeat of step 2 (2026-12-24)

Run by Pipec on `main` at `1039f539`, with `DOCUMENT_UNCUED_ENABLED` not yet turned on. Pipec's
verdict: both answers right, fast, and the laptop's fans stayed quiet. Six turns, no error, all by
the streaming route. The time is the server's, until the last sentence is synthesized.

| Turn | Total | Speech to text | Model |
|---|---|---|---|
| Greeting, the first turn after the start | 28.5 s | 4.6 s | 20.5 s |
| Small talk | 5.1 s | 2.2 s | 2.7 s |
| Definition from the manual, the first document question | 14.3 s | 2.4 s | none |
| Definition from the manual, second term | 7.1 s | 2.5 s | none |
| A question about the owner's family | 4.6 s | 2.3 s | none |
| «¿Qué sabes de mí?» | 5.5 s | 2.2 s | none |

The configuration Pipec keeps as the baseline, as the log and `ollama ps` show it: Whisper
`medium`, Piper `es_MX-ald-medium` on the CPU, `qwen2.5:3b` for the conversation,
`qwen3:4b-instruct-2507-q4_K_M` for the memory proposals, `granite-embedding:278m` for the search,
`buffalo_l` for the face, schema version 27.

Two things to watch: the free memory was about 1 GB during the turns and 430 MB at its lowest, with
Chrome partly open; and the voice was verified in the two longer clips (3.9 s and 6.0 s) and
`unknown` in the four clips under 2 s, where the face alone identified the owner.

## The gate

`just gate` green on 2026-12-23 with the final code (`77008007`): 13,788 passed and 1 skipped in
parallel, 193 passed in the serial pass, lint and types clean, the audit clean with one advisory
ignored (CVE-2026-137940, Pillow, no fixed version). An earlier run the same day was stopped by the
laptop's low memory at 64 %; its three failures passed alone and did not come back.

## Known limits

- **Addresses.** A bare name is an address only with an ending of a closed list, so one with another
  ending is read aloud, and so are a numeric address with a port of one to three digits, a
  mixed-case name («BANCO.Cl/premio») and «na.cl/…» or «k.cl/…», which are read as salts. A scrap
  after a glued mark can be heard. Three odd shapes still lose the word glued to them:
  «www.x.cl-No.Tome», «https://x.de.jamás» and «https://x.cl:Nunca:ana@…», and so do words after
  «-», «=» or «_» inside a path and a number of four or five digits after «:». The rule when in
  doubt: the text is said, because losing a word of a health text is worse than hearing an address.
- **Definitions.** «¿Me dices qué es X?» and «¿qué es X y cómo funciona?» are not definition
  questions; «X son …» without a determiner is no definition.
- **Recordings.** A sentence with «no» keeps the next one with it, so a note that holds one right
  before the answer still gets «Es largo y tiene una excepción…» (F-17 only partly closed).
- **PDF files.** An action in a damaged PDF that the parser cannot resolve is not seen, and bookmarks
  are not inspected; nothing in a PDF is ever run or followed
  ([ADR 0042](../adr/0042-the-threat-model-of-a-loaded-file.md)).
- **Search.** F-5 is only partly closed: a similar text that does not answer can still be quoted (29 of
  730 unrelated pairs on the bench). «Según mi documento de {X}», with a title nobody stored, searches every document. A
  section in another language than the question can still be quoted on one shared word.
