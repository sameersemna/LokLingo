# Step 10 — Frontend Opt-In And E2E

## Delivered

- Settings panel OCR engine selector: PaddleOCR (default), Unlimited OCR, Auto.
- Preference persisted in local storage.
- Optional `ocr_engine` passed to PDF and image jobs.
- Job detail engine badge.
- API types for `engine`, `quality`, `fallback_from`, and `warnings`.
- Playwright test `e2e/tests/unlimited-ocr-opt-in.spec.ts`, skipped unless
  `LOKLINGO_E2E_UOCR=1`.

## Verified

```text
Running 1 test using 1 worker
[chromium] › tests/unlimited-ocr-opt-in.spec.ts
  1 passed (14.8s)
```

The test generated a PDF in Chromium, submitted it with `ocr_engine=unlimited` and
`force_ocr=true`, polled the job, and asserted `completed` plus the reported engine.

- Frontend build, 38 tests, and lint pass.
- Canary runner: 2/2 jobs completed (1 page 2.0 s; 10 pages 24.0 s).

## Pending

- Browser E2E against real image upload/overlay rendering (the PDF opt-in flow is covered).
- Real-user canary traffic.
