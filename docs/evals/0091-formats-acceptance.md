# Plan 0091 — hardware acceptance (Task 10)

> **Status:** **Accepted** by Pipec on 2026-11-30, with one step cut by its time limit (5b, handed
> to Plan 0092) and seven fixes found on hardware, each with its RED test first. Outcomes, times
> and counts only: no read text, no file name of Pipec's and no value of a real document.

## Setup

- The development laptop (Windows 11, 15.7 GiB of RAM, MX450 2 GiB), branch
  `feat/0091-more-document-formats`. Whisper `medium` on the GPU; the OCR (RapidOCR) and PDFium on
  the CPU.
- `iroko-admin docs add` run by Pipec with the server stopped, under the owner's PIN.
- **Before the session:** a backup of the real database (`data/backups/pre-0091-…`: integrity
  `ok`, every table's count equal, 4 documents and 20 sections); then the server started once and
  stopped, which applied migration 024 (schema version 24; `iroko-admin health`: healthy, 0
  faults).
- Pipec's own files, kept out of the repository.
- **The closing criterion** (Pipec, during the session): this plan opens each format and takes its
  text; it fixes what fails, loses text or leaves text unsearchable. How a table or a form is laid
  out or labelled is reading quality, Plan 0092's.

## Steps

| # | File | Expected | Outcome |
|---|---|---|---|
| 1 | A Word file of Pipec's, a form (`sensitive`) | stored as `docx`, its sections and first lines shown | **Two fixes, then passed.** (a) 890 of its 908 characters sit in content controls (`w:sdt`) inside a table, which python-docx's paragraphs and cells skip, so only 20 characters were stored: fixed in `9fd7791` (the body walked as XML, entering every content control). (b) Its first table row, a name in merged-looking cells, became every field's label: fixed in `8e8efdf` (a Word table read row by row, «cell; cell», a repeated cell read once). Loaded again: 1 section with its vector, 10 lines; every word of the file present (12 of 12 distinct words) |
| 1 | An Excel file of Pipec's (`normal`) | stored as `xlsx`, one section per sheet, rows with their headers | **Two fixes, then passed.** First load: 141 sections, 68,814 characters, but the step 6 question showed every sheet folded into one line and cut mid-row: fixed in `6e11ac8` (each row kept whole and apart; a blank line ends a quoted sentence) and `528f29a` (a one-cell title row above a table is not its header row). The next load: 88 sections, one of them (1,092 characters, 480 digits) past the embedding model's 512 tokens, kept by its words only (1,050 characters fit, measured against the local Ollama): fixed in `49d9cb5` (sheet and CSV sections cut at 800 characters). Final load: 110 sections, 69,549 characters, 110 of 110 with a vector |
| 2 | A CSV exported from Excel (`normal`) | accents right | **Pass, accents not exercised:** 1 section, 724 characters, `;` found as the delimiter; no replacement character and no mojibake, but the file holds no accented letter (the Windows-1252 decoding stays covered by the unit tests). A first try named a file never saved, and read «No pude leer ese archivo»: fixed in `4e97224` («No encuentro ese archivo; revisa la ruta.»). It was stored before the title-row fix and was not loaded again (Pipec): its text is whole |
| 3 | A photo of an identity card with its QR code and barcode (PNG, `sensitive`) | its text stored, the codes never read and not refusing it (ADR 0042 decision 3) | **Pass:** 1 section, 334 characters; Pipec confirmed the text is his card's |
| 3 | A JPG image (`normal`) | its text stored | **Pass:** 1 section, 27 characters. A repeated load of the same file was refused «ya está guardado» before it was read |
| 4 | A WhatsApp voice note (`.ogg`, Opus inside, about 2 minutes, `normal`) | transcribed | **Pass:** «Leyendo… minuto 1 de 2» to 2 of 2; 1 section, 1,156 characters; the first lines are the spoken Chilean Spanish, legible, with one regional word misheard; 1 of 1 sections embedded |
| 4 | A short iPhone video (`.MOV`, 63 MB, mostly music) | its sound transcribed | **Failed, fixed.** 1 section of 465 characters that were the Whisper initial prompt («…robot doméstico llamado Iroko») repeated: the media reader decoded with the conversation prompt, and Whisper returns it as speech on music. Fixed in `fca21c9` (recordings decoded with no prompt); the source removed with `docs remove` |
| 4 | A short video with one spoken sentence (`.mp4`, 18 MB) | its sound transcribed | **Pass:** 1 section, 78 characters, Pipec confirmed it is the one sentence said; no prompt echo. Loading it again was refused «ya está guardado» before it was read |
| 4 | A 718 MB video | refused by size | _Optional, not run_ |
| 5a | A 4-page scanned PDF (`sensitive`) | read with progress | **Pass:** «Leyendo… página 1 de 4» to 4 of 4; 11 sections, 8,931 characters; the first lines legible; 11 of 11 sections embedded at once |
| 5b | A 750-page scanned PDF (`sensitive`) | read with progress, under 4,000 sections | **Cut by its time limit, nothing stored:** progress ran at about 4 s per page at the start, then the child was cut by its limit (5 s per page + 60 s) with «Ese archivo tardó demasiado en leerse; no lo guardo». The database kept its 9 documents and 176 sections. Handed to Plan 0092 (a deadline per page, ADR 0043; Pipec, 2026-11-30) |
| 6 | One voice question per kind, server and robot up, Pipec alone in front of the camera | answered by quotation | **3 of 3.** (a) The sheet, «según mis documentos, ¿cuánto fue el teléfono en noviembre?»: first answered with the sheet's first rows (the fold of step 1); after the fixes, the telephone row quoted. (b) The scanned PDF (`sensitive`): the document quoted. (c) The voice note: «según mis documentos, ¿qué dice el audio de WhatsApp sobre el embargo?» read «No lo encuentro en tus documentos.» (the trace: `named=0, specific=1, rejected=21`; «WhatsApp» is the note's title, not in its text, and the «según mis documentos» shape left it as a word the text must hold); asked without the note's name, the note quoted. The cue's behaviour is Plan 0088's, handed to Plan 0092 |

## Verification

- Every fix above with its test written first and seen failing; the document, recall and paper
  tests (1,220) green after the row fix.
- Before the merge: the CI selection, `just gate`, `ruff`, `mypy`, `pyright` (see the PR).

## Handed to Plan 0092

The 750-page scan (5b); a generic layout for tables and forms (merged cells down a column, several
tables on one sheet); a specific word that is a document's title; the stored CSV of step 2, which
keeps its title before each line.
