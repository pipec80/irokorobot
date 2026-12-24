# Plan 0096 — hardware acceptance (Task 8 Step 4)

> **Status:** **Partial, with a decision** (2026-12-24). The question with no cue failed, and Pipec
> decided to keep the cue as the way to ask a document and `DOCUMENT_UNCUED_ENABLED` off. The exam and
> the relative were not run. Outcomes, times and counts only: no title of Pipec's, no read text.

## Setup

The development laptop, `main` at `1039f539`, schema version 27, 19 stored documents (1,876 sections).
The server and the robot run by Pipec, with `DOCUMENT_UNCUED_ENABLED=true` for this check only. A
backup of the real database before the sitting (`data/backups/pre-0096-…`).

## Steps

| # | What was run | Expected | Outcome |
|---|---|---|---|
| 1 | A definition the stored manual holds, asked with no cue, three times | the manual answers | **Fail, 0 of 3.** The log shows the search ran twice and found nothing; once it did not run. Each turn went on as ordinary conversation |
| 2 | Five ordinary questions that stay conversation | no document | **Not run:** the switch stays off |
| 3 | The last exam, and one of its values with its range | read, never interpreted | **Not run:** Pipec has no exam to load yet; it was an example |
| 4 | One relative with context | the fixed fact, then what was told | **Not run** |
| 5 | The wait the consult adds, said by the owner | not noticeable | **Not judged:** the switch stays off |

With the cue («según mi documentación, ¿qué es…?») the same manual answered 3 of 3 that day
([Plan 0094's record](0094-document-adjustments-acceptance.md)).

## Why the question with no cue failed

Measured after the sitting on a scratch copy of the backup, deleted afterwards.

| Cause | Detail |
|---|---|
| The transcript | «relé» was heard as «relay» and «re-le», words the manual does not hold |
| No question mark | «Que es un relé.», with neither a mark nor an accent, is not taken as a question, so no search ran |
| The limit | Even «¿Qué es un relé?», well heard, is not found: its nearest section is at 0.439 and the limit is 0.281 |

- **What the bench missed:** only 3 of its 60 questions with an answer ask «¿qué es…?» or «¿qué
  significa…?», and a question that short lies far from a long section. Its 24 of 30 does not hold for
  definitions.
- **Longer questions are found with no cue** on the same copy: «¿Cómo se conecta un relé a la ESP32?»
  (0.209), «¿Qué es la ESP32?» (0.136) and «¿Qué es un sensor ultrasónico?» (0.274).
- **The first search after a start is slow:** about 10 s and 13 s in the two sessions, while the
  embedding model loads. A question with no cue waits 5 s, so the first one can be missed.

## The decision (Pipec, 2026-12-24)

The cue is the way to ask a document, and the switch stays off. The owner says where to look; the
answer names its document and page, or says that it does not find it. Polishing the guess would delay
the project for what the cue already does. The code stays, switched off, to be improved later.

The closed forms, the exam's line and the relative's context do not depend on the switch.

## Left for later

- **A fix tried and not adopted.** A definition question is also answered by a section that literally
  defines the term, whatever its distance, and «que es X» with no mark counts as a question. On the copy
  it found «relé» both ways and took none of 24 ordinary questions. It does not help a term heard wrong,
  nor one the document never defines in a sentence.
- **The exam's check,** when there is an exam to load, and the relative's check.
