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

A clean real 200-page table-heavy run remains **pending**. It should be executed
asynchronously with a larger budget and a table-specific strategy; it is not safe to enable
this path as a default.

## Rough text-layer comparison

Comparing the first 10 UOCR pages with `pdftotext -layout` gave CER 0.3821 / WER 0.6807.
This is **not** a valid quality score: the reference includes dot-leader table-of-contents
rows, page furniture, and layout spacing that the OCR text does not reproduce. It is
recorded only to show why text-layer comparison is insufficient; real quality review needs
human-checked ground truth.

## Conclusion

Unlimited OCR v1 can process a real 100-page technical specification with complete page
coverage and no degeneration after the new caps. Real 200-page/table-heavy documents remain
a long-running, asynchronous workload and require further quality validation.
