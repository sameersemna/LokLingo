# Real-Corpus Quality Gate — English and German

Status (2026-11-04): **English and German pass the corpus gate.** Automatic routing stays
disabled (`OCR_UNLIMITED_LANGS` empty) until the real-user canary also passes.

## Corpus

72 single-page samples, 36 per language, built from openly licensed, born-digital PDFs and
kept locally in `ocr-service/eval-data/` (git-ignored; sources and licenses in
`eval-data/SOURCES.md`). Per language: 6 pages × 4 features (heading-heavy, table-heavy,
formula-heavy, multi-column) at 200 DPI, plus 3 simulated scans per feature (skew, blur,
noise, JPEG q55).

| Language | Heading | Table | Formula | Multi-column |
| --- | --- | --- | --- | --- |
| en | NIST SP 800-63B | EIA Monthly Energy Review | NIST FIPS 197 | Congressional Record |
| de | Grundgesetz | Bundesbesoldungsgesetz | Anreizregulierungsverordnung | Bundestag Plenarprotokoll 20/100 |

References are the PDF text layer (`pdftotext`), **not** human-transcribed ground truth.
UOCR ran through `request_unlimited_image` (the `eval_unlimited.py` path) at the pinned
revision `8249d20b…` with the 2,048-token page cap; Paddle ran through `_ocr_pil_image`.

## Metrics

- **CER/WER (norm):** `eval_ocr` CER/WER after removing UOCR HTML/Markdown/LaTeX
  delimiters. This still penalises LaTeX formulas and reading-order differences.
- **Content CER:** NFKC, LaTeX commands and tags removed, letters and digits only. Robust
  to small-caps splits, ligatures, dot leaders, and markup, but still order-sensitive.
- **Number F1 (tables):** order-independent multiset F1 of numeric tokens.

Medians per group; "UOCR better" counts pages where UOCR content CER < Paddle.

| Group | n | Paddle CER | UOCR CER | Paddle content CER | UOCR content CER | UOCR better |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **de** | 36 | 0.126 | 0.003 | 0.122 | **0.001** | 35/36 |
| de/heading | 9 | 0.174 | 0.001 | 0.169 | 0.000 | 9/9 |
| de/table | 9 | 0.444 | 0.075 | 0.526 | 0.077 | 9/9 |
| de/formula | 9 | 0.116 | 0.002 | 0.111 | 0.002 | 9/9 |
| de/multi_column | 9 | 0.050 | 0.004 | 0.036 | 0.001 | 8/9 |
| de/simulated_scan | 12 | 0.125 | 0.002 | 0.122 | 0.001 | 12/12 |
| **en** | 36 | 0.165 | 0.276 | 0.101 | **0.078** | 25/36 |
| en/heading | 9 | 0.082 | 0.059 | 0.080 | 0.054 | 8/9 |
| en/table | 9 | 0.389 | 0.441 | 0.318 | 0.343 | 4/9 |
| en/formula | 9 | 0.250 | 0.537 | 0.192 | 0.080 | 8/9 |
| en/multi_column | 9 | 0.066 | 0.036 | 0.053 | 0.031 | 5/9 |
| en/simulated_scan | 12 | 0.129 | 0.276 | 0.092 | 0.072 | 7/12 |

Table number F1 (mean): **en** Paddle 0.971 / UOCR 0.980; **de** Paddle 0.993 / UOCR 1.000.
The largest English gap is on scans (EIA p095 scan: 0.936 vs 0.990).

No UOCR page was flagged degenerate or truncated. Per-sample data:
[`real-corpus-eval.json`](real-corpus-eval.json).

## Interpretation

- **German:** UOCR is better on every feature and condition, including simulated scans.
  Paddle keeps umlauts/ß (1,284/1,286 on clean pages) but misorders blocks (e.g. page
  headers moved to the end) and makes occasional character errors (`q`→`g`); UOCR is
  near-exact.
- **English prose, headings, multi-column:** UOCR is better (content CER 0.03–0.05 vs
  0.05–0.08).
- **English formulas:** raw CER favours Paddle only because UOCR emits LaTeX; on content
  CER UOCR is better (0.080 vs 0.192). Spot-checked German ARegV formulas (images in the
  PDF, absent from the reference) are transcribed correctly as LaTeX apart from one
  subscript `0`→`o`.
- **English tables:** text CER is inconclusive. UOCR returns every row (e.g. 75/75 year
  rows on EIA p082) as structured HTML, but `pdftotext -layout` jumbles headers and
  interleaves two-column footnotes. Order-independent number F1 shows UOCR ≥ Paddle.

## Latency

Median s/page, UOCR vs Paddle: de 27–39 vs 30–49; en heading 19 vs 33, multi-column 53 vs
89, table 134 vs 128. Overall p95: UOCR 134 s, Paddle 128 s (≈1.05×, under the canary 2×
abort threshold). Most samples ran Paddle and UOCR concurrently on one host, so absolute
latencies are inflated; dense tables near the 2,048-token cap are the slowest UOCR case.

## Limitations

- Text-layer references, not human ground truth; table structure (TEDS) and formula
  fidelity (CDM) are not scored.
- Simulated scans only; no physical scans, handwriting, or low-quality photocopies.
- One document per feature per language; government/legal style only.
- Image path only; the PDF window path was validated separately on the 200-page GLSL run.

## Decision

English and German pass the corpus gate and are the candidates for
`OCR_UNLIMITED_LANGS=en,de`. **Do not set it yet**: per
[`canary-plan.md`](canary-plan.md), automatic routing stays disabled until the operator
runs the real-user canary with explicit `ocr_engine=unlimited` and its exit criteria pass.
