# Plan 0092 — hardware acceptance (Task 18)

> **Status:** **Accepted** by Pipec (2026-12-08), with the cut below and the two fixes found on
> the hardware. Outcomes, times and counts only: no read text, no file name of Pipec's and no
> value of a real document.

## Setup

- The development laptop (Windows 11, 15.7 GiB of RAM, MX450 2 GiB), branch
  `feat/0092-document-reading-quality` at `fb1637e` (`just gate` green: 10,180 passed). The OCR
  (RapidOCR) and PDFium on the CPU; Whisper `medium` on the GPU.
- `iroko-admin docs add` run by Pipec with the server stopped, under the owner's PIN.
- **Before the session:** a backup of the real database (`data/backups/pre-0092-…`: integrity
  `ok`, schema version 24, 52 tables with every count equal, 147 document sections); then the
  server started once and stopped, which applied migration 025.
- Pipec's own files, kept out of the repository, in one local folder he fixed for these trials.
- **The cut** (Pipec, 2026-12-08): step 4 (reloading the stored documents) is not run; the long
  scan reads while the close is written.

## Steps

| # | File | Expected | Outcome |
|---|---|---|---|
| 1 | A real mixed PDF of Pipec's | the report shows pages by text and by OCR; stored | **Pass, as two files.** No PDF of Pipec's mixes both kinds of page (a census of his five other PDFs: every one is all text layer or all scan), so each path was loaded apart. (a) A 4-page typed report (`normal`): «4 con texto, 0 leídas por OCR, 0 vacías, 0 dudosas»; 6 repeated lines removed; no section dropped; under 1 s; 8 sections, 8 of 8 with a vector. (b) A 3-page scanned medical summary (`sensitive`): «0 con texto, 3 leídas por OCR, 0 vacías, 2 dudosas»; 0 repeated lines; no section dropped; 19 s; 6 sections, 6 of 6 with a vector. A PDF mixing both on its pages stays covered by the canary corpus (Task 1) and the integration tests |
| 2 | The real 750-page scan of Plan 0091 row 5b (`sensitive`) | finishes in about 50 to 60 minutes, or is cut by a page's deadline with its reason; under 4,000 sections | **Pass, slower than expected.** Read to the end, no page cut: «0 con texto, 749 leídas por OCR, 1 vacía, 733 dudosas»; 0 repeated lines removed; 39 sections dropped for a code or a key; 4,031 s (about 67 minutes, with the close being written on the same laptop); 1,430 sections (1.19 million characters), 1,430 of 1,430 with a vector; stored. Two observations: almost every page of this old photocopy reads below the OCR confidence line, so its answers will carry the doubtful phrase; and the page header repeated on every page is not removed, because the OCR reads it with small differences and the rule removes exact repeats only (deviation 2 of ADR 0043) |
| 3 | Three voice questions about each document, server up | answered by quotation with the page; one about a negation or an exception, answered whole | **Pass with two fixes, cut short.** Three rounds, 18 turns. **(1)** Five questions in free words («sobre la epicrisis, …»): no cue, so the model answered with no document text and invented medical facts about a named person (a pre-existing risk of the free path, outside this plan). **(2)** In the cue's words: «según mis documentos …» quoted the scan with its page and the doubtful phrase (6.5 s, no model); another found the scan but no qualifying sentence and said so; «¿qué temas trae el informe de {name}?» found **no document**, because the title match required the type word («informe»), which a real file's title lacks. **Fixed** (`5b84039`, deviation 9). **(3)** After the fix: the outline of the typed report, a topic per entry with its page; a quotation from it with its page; the outline and a quotation about the treatment of a pre-0092 document, with no page as expected (step 4 not run); the negation question found the named document but no sentence passed the guards, and the weak cue let the model invent an answer about it. **Fixed** in the controller, verified by its unit test only. Not covered: the scanned medical summary asked by its own name, and an exception quoted whole on real text (the canaries cover it). Gaps for Plan 0093: two titles alike, asking which documents are stored, a follow-up that names no document |
| 4 | Reload the stored documents | pages for the documents loaded before this plan | _Not run (Pipec's cut)_ |

## Verification

- Every change with its test written first and seen failing; `just gate` green on the branch
  (10,180 passed: the CI selection, the slow tests, `ruff`, `mypy`, `pyright`, `just audit`, the
  reserved-terms guard).
- The bench record: [0092-document-quality-bench.md](0092-document-quality-bench.md).
