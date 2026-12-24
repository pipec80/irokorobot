# 0042 — The threat model of a loaded file, and the formats of R2b

- **Status:** **Accepted** (2026-11-30, Pipec's hardware acceptance of
  [Plan 0091](../plans/completed/0091-more-document-formats.md),
  [record](../evals/0091-formats-acceptance.md)); proposed 2026-11-26. Pipec's decisions of
  2026-11-24 (the roadmap row *File ingestion threat model*) and 2026-11-26 (the plan's *Pipec's
  decisions*) are its source.
- **Date:** 2026-11-26
- **Builds on:** [ADR 0034](0034-documents-and-reading-through-the-camera.md) (documents, and its
  deviations 8 and 13: the caps, the child process, the file checks),
  [ADR 0041](0041-reading-and-explaining-a-paper.md) (the OCR), [ADR 0023](0023-speech-to-text-model-and-decoding.md)
  (Whisper).
- **Amends:** ADR 0034 deviation 13 (an image holding a QR code or a barcode refused a PDF whole):
  it still does for a PDF with a text layer, and no longer for a photograph or a scanned PDF,
  whose code is never decoded (Pipec, 2026-11-26).
- **Amended by:** [ADR 0043](0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
  (2026-12-08, Plan 0092): decision 3 (a code in a PDF no longer refuses it, on any page),
  decision 4 (a scan and a recording have a deadline per unit instead of a total, text-layer pages
  share one 30 s total, and the child runs under a memory cap on Windows), and the media magic
  bytes and demuxer allowlist that complete decision 1. Decision 5 (the original kept) was replaced
  by Plan 0093 (2026-12-15, ADR 0043 decision 9), and the inbox of the running server is a second
  door through the same gate (ADR 0043 decision 8); see the note under decision 5.
- **Amended by Plan 0094 (2026-12-15):** decision 6: in a PDF, a link that only points no
  longer refuses the file.
- **Delivers:** the threat model row 9b needs before more formats arrive, and the formats of R2b,
  row 9b of the [path](../roadmap/cognitive-roadmap.md#closing-path-of-conversational-memory).

## Context

1. **A loaded file is untrusted input** parsed on the server. Today three formats enter (`.md`,
   `.txt`, a `.pdf` with a text layer), each checked: it must be what its extension says, it is
   capped in size and pages, and a PDF is parsed in a child process killed at 30 s, refused whole
   with active content or a code in an image (ADR 0034 deviations 8 and 13).
2. **A household keeps more.** Word and Excel files, CSV exports, photos and screenshots of papers,
   voice notes and recorded talks, and scanned PDFs (Pipec's own: 4 to 750 pages, no text layer).
   Each new parser is new attack surface: a ZIP bomb in an Office file, a macro, a decompression
   bomb in an image, a malformed media container, a PDF built to hang its renderer.
3. **The server already holds the readers** that turn them into text: the OCR of ADR 0041
   (RapidOCR, about 1 s per photograph) and Whisper `medium` (ADR 0023). A file is loaded with
   `iroko-admin docs add` with the server stopped (or in the alta's folder), so a long reading
   competes with nothing.

## Decision

### 1. One rule for every format: checked, capped, parsed apart, never executed

Every file passes, in order: its extension in a closed table; its size under its format's cap;
its bytes are what the extension says (magic bytes, and for an Office file its content types);
then its parser runs **in a child process** with a time limit, and its text is cleaned of control
and invisible characters (today's `clean_text`). Nothing of a file is ever executed, followed or
opened: no macro, no link, no embedded object, no formula evaluated, no code decoded. Every
refusal is a closed Spanish reason for the person at the terminal; nothing logs a file's text.

### 2. The table of formats

| Extension | Stored format | Reader | Size cap | Other caps | Refused |
|---|---|---|---|---|---|
| `.md`, `.txt` | `md`, `txt` | UTF-8 (today) | 10 MB | — | not UTF-8, binary |
| `.csv` | `csv` | standard library; UTF-8, else Windows-1252 (Excel's Spanish export); `;` or `,` | 10 MB | 20,000 rows | binary |
| `.docx` | `docx` | `python-docx`: paragraphs (headings kept as headings) and tables row by row | 10 MB | 100 MB unpacked, ratio 100 | `.doc`, `.docm`, a macro part, not a Word ZIP |
| `.xlsx` | `xlsx` | `openpyxl`, read-only, cached values (no formula is evaluated), each sheet row by row with its headers | 10 MB | 100 MB unpacked, ratio 100, 20,000 rows | `.xls`, `.xlsm`, a macro part, not an Excel ZIP |
| `.pdf` with a text layer | `pdf` | `pypdf` (today) | 300 MB | 200 pages | active content; a QR code or a barcode in an image (ADR 0034 deviation 13 stands) |
| `.pdf` with no text layer (scanned) | `pdf` | each page rendered by `pypdfium2` at 200 DPI, read by the OCR | 300 MB | 1,000 pages | active content |
| `.jpg`, `.jpeg`, `.png` | `image` | the OCR, the image as taken | 20 MB | 40 megapixels | `.heic` (its only Python reader bundles the GPL x265 encoder: «guárdala como JPG») |
| `.mp3`, `.m4a`, `.ogg`, `.opus`, `.wav` | `audio` | PyAV decodes, Whisper transcribes | 500 MB | 60 minutes | no audio stream |
| `.mp4`, `.mov` | `video` | PyAV decodes the audio track only (no frame is decoded), Whisper transcribes | 500 MB | 60 minutes | no audio stream |

The table is closed: a format outside it is «Ese formato todavía no lo leo.».

*Note (Plan 0091 Task 1, 2026-11-27): the readers added, licences read before `uv add`:*
`python-docx` 1.2.0 (MIT, with `lxml` 6.2.0, BSD-3-Clause), `openpyxl` 3.1.5 (MIT, with
`et-xmlfile` 2.0.0, MIT) and `pypdfium2` 5.15.2 (Apache-2.0 or BSD-3-Clause; its bundled PDFium
159.0.8149.0 is BSD-3-Clause, FreeType under its FTL, and no AGPL, GPL or non-commercial term
binds the Windows wheel). `av` and `rapidocr` were already installed.

### 3. A code in a photograph or a scanned page is never decoded, and does not refuse the file

A photograph or a scanned page is read by the OCR, which reads printed characters only: a QR code
or a barcode in it is never decoded, followed or stored (Pipec, 2026-11-26: nearly every bill
carries one). A PDF with a text layer keeps ADR 0034 deviation 13: a code in one of its images
refuses it (Pipec, the same day). Reading a code's content stays out (the roadmap's QR row).

### 4. Time and memory in the child

A child is killed at its format's limit: 30 s for text, Office and a text-layer PDF (today's);
5 s per page plus 60 s for a scanned PDF; twice the media's duration plus 120 s for audio and
video. A Pillow and OpenCV pixel limit and pypdf's decompression limits are set in every child
that decodes. A long reading prints its progress (pages or minutes) to the terminal.

### 5. What is stored

The text only, cut into sections as today, with the format of the table; the transformation is
`original` for `md` and `txt` and `extracted` for every other format (ADR 0034 deviation 4). The
file itself, a frame of a video and an audio's samples are never stored.

*Amended by [ADR 0043](0043-the-document-memory-reading-guards-answers-and-the-loading-queue.md)
(Plan 0093, 2026-12-15):* the original file **is** now kept, in `originals/<sha256>`, opened only by
the child and deleted with its source through the deletion register. The inbox of the running server
is a **second door** through this same gate and child: a file the gate refuses leaves the inbox and
becomes a job row `refused` with its closed reason (listed by `docs queue`, never with a title), and
nothing else of it is kept. Active content still refuses a PDF whole. On the hardware the rule as it
stood then, which refused links too, refused a real 87-page manual because it carried URL links
(finding F-8 of the [acceptance record](../evals/0093-document-queue-acceptance.md)); decision 6
settles it.

### 6. A link that only points

*Added by Plan 0094 (Pipec, 2026-12-15, its decision P-1).* What in a PDF stops refusing it:
**a link annotation whose action is `/URI` or `/GoTo` (same file), or that has a plain `/Dest`;
an `/OpenAction` that is a destination array or a `/GoTo`.** Any other action type, anywhere,
still refuses (JavaScript, Launch, remote or embedded go-to, forms, named actions, rendition,
hide, reset, …), as do `/AA`, embedded or attached files, rich media, signatures and XFA. A
`/Next` chain is checked to its end. A link target is never followed, opened, downloaded or
stored. A refused file is processed again by dropping it again.

Where the check looks: every page's additional actions and `/AF` (associated files); every page
annotation's two action slots (`/A` and `/PA`), destination (`/Dest`), additional actions and
`/AF`; the catalog's open action, additional actions and permissions; the name trees of scripts
and embedded files; and the form's XFA entry and the signature fields at the top of its field
list. A destination is checked too, in `/OpenAction`, in `/Dest` and in the `/D` of a `/GoTo`: a
dictionary, an empty array, or an array holding an array or an action refuses. Actions of
bookmarks (`/Outlines`) and of form fields that are not page annotations are not inspected, as
before; the reader never runs them.

A form button with a named, hide or reset action was accepted before Plan 0094 and now refuses,
as P-1 says.

Known limit: pypdf reads a damaged file leniently. It keeps the first of two duplicate keys, and
a partial dictionary after a parse error. So an action written in damaged syntax can go unseen.
The reader never runs an action, so nothing executes.

### Deviations in execution (Plan 0091, 2026-11-30)

1. **The ZIP ratio** (100) is checked on parts larger than 1 MB only: a small Office part (a run
   of empty cells) compresses past 100 legitimately, and the 100 MB unpacked cap already bounds a
   bomb.
2. **The child's protocol:** its pages as JSON on stdout; progress (`progress <done> <total>`) and
   a refusal (`refused <reason>`) on stderr, each line prefixed by a random token the parent gives
   that run, so a line a parser library prints can neither show a reason nor extend the time
   limit. The parent shows a reason only when it is one of the closed reasons.
3. **The time limit** is 30 s until the child reports its total of pages or minutes, then decision
   4's formula, capped at 1,000 pages or 60 minutes.
4. **A recording** is transcribed in 60-second windows, one line per window (the server's Whisper
   call joins its segments).
5. **A PDF may hold 4,000 sections**, every other format 2,000 (Pipec, 2026-11-30): a 750-page scan
   gives about 2,250 and must not be refused after its reading.
6. **Known limit, not built here:** a PDF is a text-layer PDF when any page has text, so a PDF
   with text on some pages and scans on others loses its scanned pages, keeps the 200-page cap and
   the code refusal. A per-page decision, a per-page stall watchdog and a memory cap on the child
   go to the design of a server-side loading queue (Pipec, 2026-11-30).
7. **Found on hardware, fixed before the acceptance** (each with its test first): a Word form's text
   in content controls is read; a Word table is read row by row («cell; cell»), never by a header
   row; a sheet's or a CSV's header row is the first with two values or more (a one-value title
   above it stays a line); every Word, Excel and CSV line stays whole, never folded or cut, and a
   sheet's section holds at most 800 characters (figures run about 2 characters per token); a
   recording is transcribed with no initial prompt (Whisper returned it as speech on music); a
   missing file reads «No encuentro ese archivo; revisa la ruta.».
8. **The 750-page scan was cut by decision 4's total limit** on the laptop (about 4 s per page,
   then slower). ADR 0043 (Plan 0092, written in its own session) replaces it with a deadline per
   page or minute.

## Alternatives considered

- **Read a code's content now:** a QR code may carry a link or an instruction; it waits for its own
  row, as before.
- **Accept `.heic` with `pillow-heif`:** its wheels bundle `x265` (GPL); never GPL (ADR 0034
  decision 1). An iPhone exports JPG.
- **Read scanned pages from the images pypdf finds:** scanned PDFs often use JBIG2 or CCITT images
  that need external decoders; rendering the page with PDFium reads them all.
- **Parse in the server's own process:** a parser crash or a bomb would take the server down;
  the child is the boundary, as for PDFs today.
- **The vision model for photographs:** 70 to 120 s each on the laptop; the OCR reads print in
  about 1 s (ADR 0041).

## Consequences

### Positive

- The household's usual files become documents, with their source named, under the same levels
  and guards; Pipec's scanned PDFs are readable at last.
- One threat model for every format, so the next format adds a row, not a design.

### Negative

- Three dependencies more (`python-docx`, `openpyxl`, `pypdfium2`), to vet and keep current; PDFium
  is a large C++ parser, run only in a child.
- A long scanned PDF or a recording takes minutes to load; handwriting stays partial.
- A text-layer PDF with the SII stamp (a PDF417 barcode) is still refused (Pipec's choice).

## Review

Revisit when a format the household needs is refused, when a parser has a known vulnerability,
or when a text-layer bill's stamp should be accepted.
