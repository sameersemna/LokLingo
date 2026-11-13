# EN/DE OCR evaluation corpus (local, not committed)

Built 2026-11-04 from openly licensed, born-digital PDFs. Each sample is one page rendered
at 200 DPI; `simulated_scan` variants add skew (±0.8°), blur, noise, and JPEG q55. The
reference text is the PDF text layer (`pdftotext`, `-layout` except multi-column pages),
**not** human-transcribed ground truth.

| File | Source | License | Feature |
| --- | --- | --- | --- |
| `en-nist-800-63b.pdf` | NIST SP 800-63B (nvlpubs.nist.gov) | US federal work, public domain | heading |
| `en-eia-mer.pdf` | EIA Monthly Energy Review (eia.gov) | US federal work, public domain | table |
| `en-fips-197.pdf` | NIST FIPS 197 upd1 (AES) | US federal work, public domain | formula |
| `en-congressional-record.pdf` | Congressional Record, Senate, 2024-01-11 (govinfo.gov) | US federal work, public domain | multi_column |
| `de-grundgesetz.pdf` | Grundgesetz (gesetze-im-internet.de) | amtliches Werk, §5 UrhG | heading |
| `de-bbesg.pdf` | Bundesbesoldungsgesetz (gesetze-im-internet.de) | amtliches Werk, §5 UrhG | table |
| `de-aregv.pdf` | Anreizregulierungsverordnung (gesetze-im-internet.de) | amtliches Werk, §5 UrhG | formula |
| `de-bundestag-plenar.pdf` | Plenarprotokoll 20/100 (dserver.bundestag.de) | amtliches Werk, §5 UrhG | multi_column |

## Known reference limitations

- Formulas in the ARegV PDF are images and are absent from the text layer; formula pages
  score only the surrounding prose, and any formula transcription counts as insertions.
- EIA table headers are jumbled in the text layer; table CER is pessimistic for both engines.
- Multi-column reading order follows `pdftotext` default ordering, which can differ from a
  valid OCR reading order (margin markers such as `(A)`, `(B)` on Plenarprotokoll pages).
- `scan` variants are synthetic degradations, not physical scans.

Regenerate with `python3 tools/build_corpus.py .` (writes `manifest.json`); score with `tools/score.py <paddle|unlimited> <out.json>` from this directory inside an ocr-service container.
