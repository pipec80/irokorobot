# The medium OCR model against today's (2026-12-24)

Pipec asked whether a better OCR than today's exists. This compares PP-OCRv6 *small* (in use,
through RapidOCR 3.10.0) with PP-OCRv6 *medium* on his laptop's CPU, outside the project. Nothing in
the runtime changed.

**Set:** six invented cards (accents, ñ, figures) in four fonts, one of them a script that imitates
handwriting; 14 pairs of font and damage, most of them hard on purpose. 84 reads, 336 figures and 602
Spanish marks (accents, ñ, «¿», «¡»). Drawn images, not photographs of real papers.

| | Small (today) | Medium |
|---|---|---|
| Figures read | 292 of 336 (87 %) | 329 of 336 (98 %) |
| Spanish marks read | 485 of 602 (81 %) | 557 of 602 (93 %) |
| Median time per card | 0.9 s | 9.2 s |
| Peak memory, cards | 396 MB | 720 MB |
| A dense A4 page | 5.0 s, 544 MB | 64.0 s, 1021 MB |

- On sharp text both read every figure. The gap is in typewriter-like text very blurred (11 against 24
  of 24 figures) and in photographs of a screen (typewriter 10 against 20, script 20 against 23).
- **Half and half does not pay:** only the medium recognizer read 307 figures and took 51 s on the A4
  page; only the medium detector read 320, 17 s and 969 MB.
- **Today's model does not know when it reads badly.** Reading again only the cards whose lowest
  confidence is under 0.95 catches 19 of the 30 bad ones (over 2 % of characters wrong) and repeats 3
  of the 54 good ones; under 0.85 it catches 10. The other 11 were read wrong with high confidence.

**Conclusion:** the small model stays. The medium one passes the 30 s a page may take
(`DOCUMENT_UNIT_STALL_S`) and does not suit a spoken answer. It is a candidate for the nightly reading
of poor scans, and for the later board. Real papers decide it first. Other engines were not measured.
