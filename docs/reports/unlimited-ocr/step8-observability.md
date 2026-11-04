# Step 8 — Unlimited OCR Observability

## Delivered

- OCR service `GET /metrics` exposes Prometheus text metrics:
  - `loklingo_ocr_unlimited_requests_total`
  - `loklingo_ocr_unlimited_pages_requested_total`
  - `loklingo_ocr_unlimited_pages_returned_total`
  - `loklingo_ocr_unlimited_degenerate_pages_total`
  - `loklingo_ocr_unlimited_fallback_total`
  - `loklingo_ocr_unlimited_enabled`
- Structured logs for request pages, page-window splits, degeneration retries, and
  fallbacks.
- `/health` reports `ocr_unlimited_enabled`, `ocr_unlimited_ready`,
  `ocr_unlimited_backend`, and `ocr_unlimited_model`.
- Prometheus scrape job `loklingo-ocr` added to `guide/governance/prometheus/prometheus.yml`.
- Alerts added to `guide/governance/alerts/reliability-alerts.prometheus.yml`:
  - fallback detected,
  - degenerate pages detected,
  - engine enabled without traffic.

## Verified

- `/metrics` renders the metric families and `enabled` gauge.
- Metrics unit test passes.
- Prometheus and alert YAML parse successfully.
- Dev/prod/UOCR compose configs render.

## Pending

- Live Grafana dashboard panels are not added; the metrics are scrape-ready and alert rules
  are in place.
