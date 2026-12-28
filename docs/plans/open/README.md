# Open plan index

> **Status:** Work not yet closed. A plan can be implemented, partially
> implemented, deferred, or only designed and still belong here. Presence in
> this directory does not grant permission to implement.

For daily work do not choose a plan from this directory. Follow the single-WIP
[operational board](../README.md#operational-board): it lists the `NOW` item and every
closed plan with its evidence. The
[personal-companion delivery map](../../roadmap/personal-companion-delivery-map.md) and the
[conversational-memory delivery map](../../roadmap/conversational-memory-delivery-map.md) show the
code, tests, verified gaps and the delivery sequence.

| Plan | Implementation reality | Reuse | Remaining closure |
|---|---|---|---|
| [0015](0015-personal-companion-design.md) | Approved product design; PC-1 to PC-4 are closed (PC-2 and PC-3A with provisional calibrations); reference only, never an executable batch | Controller, policy/audit, V4 household tools, identity/session seam, short-term continuity, the conversation record and recall index, STT/TTS, face engine | CM-6 and CM-7 (block C, then block D), PC-5 integrated personal acceptance and PC-6 family remain open |
| [0094](0094-document-adjustments-before-9c.md) | Implemented 2026-12-23 | — | The voice-note re-read on hardware, in the sitting of 0097 |
| [0095](0095-small-fixes-of-the-0093-sitting.md) | Implemented 2026-12-23 | — | One hardware check (noise and a file in the inbox), in the sitting of 0097 |
| [0096](0096-documents-and-memories-inside-the-conversation.md) | Implemented 2026-12-24; the question with no cue stays off (Pipec) | — | The relative with context, and the exam when there is one, in the sitting of 0097 |
| [0097](0097-the-final-delivery.md) | `Ready` 2026-12-24, the `NOW` item; Part A built 2026-12-24, Part B built 2026-12-28; **Personal acceptance not passed** | The recall bench, the longitudinal evaluator, `iroko-admin`, the deletion register, the idle gate | The three gating runs, the real restic, backup and restore, the human sitting (Task 15) and the close (Task 17) |

Existing components named under **Reuse** must not be rebuilt by a later plan.

## Status rule

- `implemented` describes code, not product acceptance;
- `partial` means some named slices are reusable and others remain open;
- `design` or `ready` is not implementation evidence;
- a plan moves to `completed/` only when its own automated, review, and real
  runtime completion criteria are recorded.

The former body of this index (per-plan closing paragraphs, the Step 0 status of 2026-10-28, the
0049 audit note and the server-capsule notes) is archived in
[`docs/history/plans-open-readme-archive.md`](../../history/plans-open-readme-archive.md).
