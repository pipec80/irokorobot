# 0044 — Documents and memories inside the conversation

- **Status:** **Accepted** (2026-12-24, by Pipec, with
  [Plan 0096](../plans/open/0096-documents-and-memories-inside-the-conversation.md), which implements
  it). Decisions 1 and 6 were decided by Pipec on 2026-12-23.
- **Date:** 2026-12-24
- **Builds on:** ADR 0028 (recall), ADR 0034, ADR 0040 (the relevance gate), ADR 0041, ADR 0043
  (decision 5, the faithful answer with no model).
- **Amends:** ADR 0034 decision 3 («documents are searched only on an explicit cue») and ADR 0028
  decision 9 (a relative's name is answered by the fixed fact alone).
- **Delivers:** row 9c of the path to the finish line, as widened by Pipec on 2026-12-23.

## Context

1. Today a document answers only when the question says so («según mis documentos…», «¿qué dice el
   manual…?») or names a held title (Plan 0093 D-28). «¿Para qué sirve el losartán?» goes to the
   model, although the owner's own prescription says it.
2. Pipec's vision (2026-12-23): consult documents in the middle of a conversation, with no command;
   a strict rule if a variable one is a large change.
3. The risk is an intruder: an ordinary question answered with a document nobody asked for.
4. **Measured on 2026-12-23** (8 invented documents, 34 sections, granite-embedding:278m, 17
   questions with an answer in a document, 40 ordinary ones):

   | Rule | Right document | Intruders |
   |---|---|---|
   | Today's document gate, with no cue | 14 of 17 | 5 of 40 |
   | The same, and the nearest section under 0.34 | 13 of 17 | 1 of 40 |

   The limit 0.34 was read off this same small set: it shows the direction and is **not** a
   calibrated value. No question was answered from the wrong document.

## Decision

### 1. A question with no cue may consult the documents, last and strictly (*Pipec*)

Only a question, only for the identified owner, and only when every closed branch (secrets, sensitive
reads, household, recall, paper, cued documents, held titles) left it as ordinary conversation. It
passes the document gate **and** a second, stricter distance limit. The switch
(`DOCUMENT_UNCUED_ENABLED`, off by default) and the limit (`DOCUMENT_UNCUED_MAX_DISTANCE`) are
settings. Off leaves today's behaviour, byte for byte.

The limit is chosen on one set of invented questions and accepted on another it never saw: at most 1
intruder in 60 ordinary questions. If no limit reaches that, the switch stays off and Pipec decides.

> **In use (Pipec, 2026-12-24): the switch stays off and the cue is the way to ask a document.** On the
> robot a definition the manual holds was missed 3 of 3 times with no cue and answered 3 of 3 with it
> ([record](../evals/0096-inside-the-conversation-acceptance.md)). The code stays, to be improved later; the
> other decisions do not depend on the switch.

### 2. It says where it comes from, and is silent when it finds nothing

Found: the quotation of ADR 0043 decision 5, with the document's name and page, and no model. A
search that failed, found nothing, or found a section with no sentence to quote says nothing: the
turn is ordinary conversation, since nobody asked for a document.

### 3. A sensitive document is never volunteered

With no cue only `normal` documents are searched. When the identified owner, with no second face in
view, names a `sensitive` title with no cue, the robot says a fixed phrase that names no title: «Eso
está en un documento reservado. Pregúntamelo diciendo «según mis documentos».» With a second face, or
to anyone else, nothing changes: the phrase would tell that one exists.

### 4. More ways of asking, all closed

«¿qué dicen mis documentos sobre…?», «¿tengo algún documento sobre…?», «¿tengo algo sobre…?», «¿qué
me recetaron para…?», and the newest one of a kind: «¿cuál (cuándo) fue mi último examen?», «¿qué dice
mi último examen sobre…?». «Último» is the newest **document date**; a document with no date never
wins, and when none has one the robot says so.

### 5. A relative's name is answered with context

The fixed fact stays first. When it names exactly one person and the owner is identified, what the
owner told that names that person follows, worded as recall words it today (from what was found only,
with its template when the model fails), and then a pending topic that names them, by template. Nothing
found: today's answer, byte for byte. A `medical` topic is never added.

### 6. A result is read next to its own range (*Pipec*)

When one line of an exam holds a name, one value and its printed reference range, it is read «Glucosa:
92 mg/dL; el examen indica de 70 a 99». With no range on that line only the value is read: the robot
adds none of its own. A line with two values and no way to tell them apart is quoted as written. The
robot never says whether a value is good or bad, not even with the laboratory's own mark (H, L, *),
and ADR 0041's fixed phrase stays.

## Alternatives considered

- **The model decides when to search:** slower, not repeatable, and unreliable in a 3B model.
- **Always search and hand the text to the model:** the answer stops being a faithful quotation.
- **Keep the cue mandatory:** no intruders, and the vision is not met.

## Consequences

- An ordinary question costs one embedding more, measured on the laptop before the switch is on.
- Some intruders will remain. The document's name in the answer is what lets the owner notice.
- A relative's answer takes the time of one local model call more, only when something was found.
- With no internet it works the same: everything is local.

## Not decided here

Learning from documents (stories, school books): after the finish line. Several people in one answer
(«¿cómo se llaman mis hijos?») keep the fixed fact alone.

**A specialist profile (Pipec's direction, 2026-12-24).** The owner's memory and documents are asked
first, and only then the model or another source. A companion of a veterinarian would be loaded with
the books of the trade and would look there with no cue. It needs its own plan and a measurement with
many books: today's figures come from 19 documents. Any source on the internet needs its own ADR.
