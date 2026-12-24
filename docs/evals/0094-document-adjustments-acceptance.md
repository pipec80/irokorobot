# Plan 0094 — hardware acceptance (Task 8)

> **Status:** **Partial** (2026-12-23). Steps 1 and 4 passed. Step 2 is repeated and step 3 is run
> in the last sitting of the line, together with the other checks that need Pipec (Pipec,
> 2026-12-23: every human test at the very end). Outcomes, times and counts only: no read text, no
> file name or title of Pipec's.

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
| 2 | «Según mi documentación, ¿qué es un relé?» and a second question about the manual | the document answers, no model | **Partial; to repeat.** The cue was heard and the right document answered with no model, but the passage was a wiring instruction and not the definition. Task 11 was added for it and is not yet tried on hardware |
| 3 | A stored voice note offered by `docs review --rereads`, approved, then asked about | a passage is read; no PDF offered | **Not run yet.** The server queued the re-read of the note by itself (heavy lane) |
| 4 | The minutes until every section of the manual has a vector | 5 minutes of idle at most | **Pass.** 149 of 149 in 42.3 s, one tick, 80 s after the store. In Plan 0093, 105 sections needed about 40 minutes |

## Findings of the sitting

| # | Finding | Where it went |
|---|---|---|
| G-1 | A copy of the manual re-saved through a printer failed units and was cancelled: the laptop had little free memory and the child little CPU | A known limit: the units are retried, and the read is meant for a laptop with memory free |
| G-2 | A web address printed in a document would be read aloud character by character. No link is ever opened: a probe of the parser on the manual saw no connection and no process started | **Task 10:** an address is said as «un enlace» |
| G-3 | A definition question got a passage that only names the term | **Task 11:** a sentence that defines the term goes first |
| G-4 | A greeting took 219.7 s and a document question 99.7 s. 27.9 GB were committed on 16 GB of RAM; after closing Docker and Chrome, 14.5 GB | Likely paging, not proven. The repeat of step 2 measures it with those programs closed |
| G-5 | A short «Si» does not approve a review; only the exact «SI» does | **Kept on purpose** (Pipec, 2026-12-23) |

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
