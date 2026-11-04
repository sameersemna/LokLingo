# Real-Document Validation — GLSL 4.60.7 Specification

## Document

- Source: local `GLSLangSpec.4.60.pdf`
- Pages: 238; first 100 pages used for the completed run
- Content: real specification text, tables, code, and section headings
- DPI: 150
- Engine: Unlimited OCR v1, Transformers backend, revision `8249d20b...`

## 100-page result

- Status: HTTP 200
- Pages: 100/100
- Characters: 217,905
- Empty pages: 0
- Warnings: 0
- Degenerate flags: 0
- Runtime: **1,608.6 s (~26.8 min, ~16 s/page)**
- Page 1 begins with the correct document title/version; page 100 contains plausible GLSL output-variable content.

## 200-page attempt

The first 200-page attempt exceeded the 30-minute client timeout while generating a runaway
table around page 186. After adding a 4,096-token page budget and degeneration retry, a second
200-page attempt reached page 179 but still generated **369 repeated table rows**; it was
stopped rather than returning a corrupt document.

Mitigations added afterward:

- Per-page output budget reduced further to **2,048** tokens.
- Degenerate-page retry uses a **1,024**-token budget.
- Sidecar caps v1 total context using the requested output budget.
- Table rows above 80, excessive characters, and repeated lines trigger degeneration flags.
- Backend Unlimited provider timeout raised to 3,600 s.

## 200-page result (2026-11-04, 2,048/1,024 caps)

Pages 1–200 at 150 DPI, run in 10-page chunks through `_ocr_pdf_with_unlimited` (same
5-page windows, overlap, splitting, and retries as the service) from a one-off OCR
container; the production OCR service stayed on Paddle.

- Pages: **200/200**, in order; 0 empty, 0 truncated
- Characters: 437,966
- Runtime: **2,882 s (~48 min, ~14.4 s/page)**; the 181–190 chunk took 388 s because of
  one window split and one retry
- Max table rows on a page: 40 (page 70); no runaway tables. Pages 179–186, which failed
  in both earlier attempts, came back clean (≤ 28 rows each)
- One degeneration retry (page 189, recovered) and one 5→3 page-count mismatch (split
  and recovered)
- Degenerate flags: **1 (page 190), a false positive.** The page has six display
  equations, transcribed correctly; the 6 `\[` and 6 `\]` delimiter lines pushed
  `repeated_line_ratio` to 0.417 (> 0.4). The text after the equations matches the source.
- Page 200 begins with the correct `imageAtomicMin` syntax table.

The run was set to stop at the first degenerate flag. It stopped at page 190; the
flag was reviewed as a false positive and the run resumed for pages 191–200.

Fix applied after review: `repeated_line_ratio` now excludes lines containing only
`\[`, `\]`, or `$$`, so formula-heavy pages are not flagged as degenerate. Regression
tests cover display-equation and `$$` delimiter pages while preserving genuine
repeated-content detection.

Table-heavy long documents no longer degenerate at these caps. They still run ~48 min
per 200 pages, so they need async job handling, and automatic routing still waits on
the corpus quality gate and canary.

## Rough text-layer comparison

Comparing the first 10 UOCR pages with `pdftotext -layout` gave CER 0.3821 / WER 0.6807.
This is **not** a valid quality score: the reference includes dot-leader table-of-contents
rows, page furniture, and layout spacing that the OCR text does not reproduce. It is
recorded only to show why text-layer comparison is insufficient; real quality review needs
human-checked ground truth.

## Conclusion

Unlimited OCR v1 can process a real 100-page technical specification with complete page
coverage and no degeneration after the new caps, and a real 200-page table-heavy run now
completes 200/200 pages (the one false-positive flag on an equation page has been fixed
in the detector). These remain a long-running, asynchronous workload and still need
corpus quality validation.
