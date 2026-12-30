# Ollama Unavailable Recovery

Symptoms:
- `/api/v1/health/dashboard` shows Ollama down
- OCR correction or translation requests lose quality or fail over
- The configured external Ollama API is unreachable or lacks the required model

Recovery steps:
1. Check the external Ollama service and its logs on the host running it.
2. Confirm the configured model is present with `ollama list` on that host; pull it if missing.
3. Check `OCR_OLLAMA_BASE_URL` for OCR correction and VLM fallback, and `OLLAMA_BASE_URL` for backend translation. Both must be reachable from their respective containers.
4. For host Ollama, check its listening address and firewall rules for Docker network access. The Compose default for OCR is `http://host.docker.internal:11434`.
5. Disable optional OCR correction or VLM fallback until connectivity is restored; PaddleOCR remains available.

Escalation:
- If Ollama cannot start, check disk space and the external service's model storage.
