from __future__ import annotations

import base64
import difflib
import json
from collections.abc import AsyncIterator, Iterator
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
import io
import logging
import os
import tempfile
import threading
import time
from typing import Annotated, Any, Protocol
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

import numpy as np
from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from paddleocr import PaddleOCR
from pdf2image import convert_from_path, pdfinfo_from_path
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile
import unlimited_ocr

OCR_UNLIMITED_ENABLED = unlimited_ocr.OCR_UNLIMITED_ENABLED
OCR_UNLIMITED_BASE_URL = unlimited_ocr.OCR_UNLIMITED_BASE_URL
OCR_UNLIMITED_MODEL = unlimited_ocr.OCR_UNLIMITED_MODEL
OCR_UNLIMITED_BACKEND = unlimited_ocr.OCR_UNLIMITED_BACKEND
OCR_UNLIMITED_LANGS = unlimited_ocr.OCR_UNLIMITED_LANGS
OCR_UNLIMITED_FALLBACK_TO_PADDLE = unlimited_ocr.OCR_UNLIMITED_FALLBACK_TO_PADDLE
OCR_UNLIMITED_DPI = unlimited_ocr.OCR_UNLIMITED_DPI
OCR_UNLIMITED_MAX_OUTPUT_TOKENS_PER_PAGE = unlimited_ocr.OCR_UNLIMITED_MAX_OUTPUT_TOKENS_PER_PAGE
OCR_UNLIMITED_RETRY_OUTPUT_TOKENS = unlimited_ocr.OCR_UNLIMITED_RETRY_OUTPUT_TOKENS
OCR_UNLIMITED_MAX_PAGES_PER_REQUEST = unlimited_ocr.OCR_UNLIMITED_MAX_PAGES_PER_REQUEST
OCR_UNLIMITED_PAGE_OVERLAP = unlimited_ocr.OCR_UNLIMITED_PAGE_OVERLAP
# Request timeout stays app-local, mirroring the OCR service configuration.

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


def _get_env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %d", name, raw, default)
        return default
    if value <= 0:
        logger.warning("Non-positive %s=%r; using default %d", name, raw, default)
        return default
    return value


def _get_env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %.3f", name, raw, default)
        return default
    if not (0.0 <= value <= 1.0):
        logger.warning("Out-of-range %s=%r; using default %.3f", name, raw, default)
        return default
    return value


MAX_PDF_UPLOAD_BYTES = _get_env_int("MAX_PDF_UPLOAD_BYTES", 100 * 1024 * 1024)
MAX_PDF_PAGES = _get_env_int("MAX_PDF_PAGES", 200)
MAX_PDF_DPI = _get_env_int("MAX_PDF_DPI", 300)
OCR_TARGET_DPI = _get_env_int("OCR_TARGET_DPI", 300)
OCR_MIN_CONFIDENCE = _get_env_float("OCR_MIN_CONFIDENCE", 0.72)
OCR_CORRECTION_ENABLED = os.getenv("OCR_CORRECTION_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
OCR_CORRECTION_MODEL = os.getenv("OCR_CORRECTION_MODEL", "Keyvan/german-ocr").strip() or "Keyvan/german-ocr"
OCR_CORRECTION_TIMEOUT = _get_env_int("OCR_CORRECTION_TIMEOUT", 25)
OCR_CORRECTION_MAX_RETRIES = _get_env_int("OCR_CORRECTION_MAX_RETRIES", 2)
OCR_CORRECTION_BLOCK_CONFIDENCE_THRESHOLD = _get_env_float("OCR_CORRECTION_BLOCK_CONFIDENCE_THRESHOLD", 0.80)
OCR_CORRECTION_CHUNK_CHARS = _get_env_int("OCR_CORRECTION_CHUNK_CHARS", 1400)
# Languages eligible for LLM post-correction (ISO 639-1 codes, comma-separated).
# "auto" allows correction when no explicit language hint was supplied.
OCR_CORRECTION_LANGS = {
    code.strip().lower()
    for code in os.getenv("OCR_CORRECTION_LANGS", "de,auto").split(",")
    if code.strip()
} or {"de", "auto"}
# Minimum difflib similarity ratio between an original OCR line and its LLM
# correction. Lines below this are rejected as likely hallucinations — zero-shot
# LLM correction can degrade CER (arXiv:2502.01205), so large rewrites of a
# single line are treated as unsafe.
OCR_CORRECTION_MIN_SIMILARITY = _get_env_float("OCR_CORRECTION_MIN_SIMILARITY", 0.55)
# VLM OCR fallback: for scripts where PaddleOCR is weak or has no dedicated
# model (Arabic-script languages; Bengali — PaddleOCR has no official bn model,
# see PaddleOCR discussion #17751), re-OCR low-confidence pages with a
# vision-language model served by the local Ollama instance
# (KITAB-Bench, arXiv:2502.14949: VLMs beat PaddleOCR by ~60% CER on Arabic).
OCR_VLM_FALLBACK_ENABLED = os.getenv("OCR_VLM_FALLBACK_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
OCR_VLM_MODEL = os.getenv("OCR_VLM_MODEL", "qwen2.5-vl").strip() or "qwen2.5-vl"
OCR_VLM_LANGS = {
    code.strip().lower()
    for code in os.getenv("OCR_VLM_LANGS", "ar,ur,fa,he,bn").split(",")
    if code.strip()
} or {"ar", "ur", "fa", "he", "bn"}
OCR_VLM_CONFIDENCE_THRESHOLD = _get_env_float("OCR_VLM_CONFIDENCE_THRESHOLD", 0.72)
OCR_VLM_TIMEOUT = _get_env_int("OCR_VLM_TIMEOUT", 60)
# Confidence assigned to VLM-produced blocks: high enough to pass downstream
# min-confidence filters, below 1.0 to stay distinguishable from verified text.
OCR_VLM_BLOCK_CONFIDENCE = 0.85
# Surya OCR engine (optional, lazy-loaded): multilingual line-level OCR
# (91 languages, incl. Arabic/Devanagari/Bengali) as a middle fallback tier
# between PaddleOCR and the VLM. Requires the surya-ocr package + torch;
# absent package degrades gracefully to the next tier.
OCR_SURYA_ENABLED = os.getenv("OCR_SURYA_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
OCR_SURYA_LANGS = {
    code.strip().lower()
    for code in os.getenv("OCR_SURYA_LANGS", "ar,ur,hi,bn,fa").split(",")
    if code.strip()
} or {"ar", "ur", "hi", "bn", "fa"}
OCR_SURYA_CONFIDENCE_THRESHOLD = _get_env_float("OCR_SURYA_CONFIDENCE_THRESHOLD", 0.72)
# Ensemble reconciliation: when both PaddleOCR and Surya produce blocks for a
# low-confidence page, merge per-block by bbox overlap, keeping the
# higher-confidence text (ensemble voting improves char accuracy — arXiv:1802.10038).
OCR_ENSEMBLE_ENABLED = os.getenv("OCR_ENSEMBLE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
OCR_ENSEMBLE_IOU_THRESHOLD = _get_env_float("OCR_ENSEMBLE_IOU_THRESHOLD", 0.3)
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://loklingo-ollama:11434").strip() or "http://loklingo-ollama:11434"
OCR_UNLIMITED_REQUEST_TIMEOUT = _get_env_int("OCR_UNLIMITED_REQUEST_TIMEOUT", 600)
OCR_SHARED_STORAGE_DIR = os.path.realpath(os.getenv("OCR_SHARED_STORAGE_DIR", "")) if os.getenv("OCR_SHARED_STORAGE_DIR", "") else ""

try:
    # Pillow <10: Image.LANCZOS. Pillow >=10: Image.Resampling.LANCZOS enum exists
    # but the value is no longer accepted by Image.rotate/resize — using it raises
    # `ValueError: Image.Resampling.LANCZOS (1) cannot be used`. Fall back to BICUBIC
    # (high quality, valid in both Pillow 9 and 10+).
    _PILLOW_VERSION = tuple(int(x) for x in Image.__version__.split('.')[:2])
except Exception:  # pragma: no cover - defensive default
    _PILLOW_VERSION = (0, 0)

if _PILLOW_VERSION >= (10, 0):
    _RESAMPLE_LANCZOS = Image.Resampling.BICUBIC
else:
    try:
        _RESAMPLE_LANCZOS = Image.Resampling.LANCZOS
    except AttributeError:  # pragma: no cover - older Pillow fallback
        _RESAMPLE_LANCZOS = Image.LANCZOS

@asynccontextmanager
async def _log_startup_config(app: FastAPI) -> AsyncIterator[None]:
    """Log the configured runtime parameters and verify the optional
    OCR-correction model is reachable.

    Replaces the deprecated ``@app.on_event("startup")`` hook. Runs once
    at process start; raises if the model check fails when correction is
    enabled (fail-fast, so the orchestrator can re-route traffic).
    """
    logger.info(
        "OCR service startup: host=0.0.0.0 port=8000 shared_dir=%s max_pdf_bytes=%d max_pdf_pages=%d max_pdf_dpi=%d",
        OCR_SHARED_STORAGE_DIR or "<disabled>",
        MAX_PDF_UPLOAD_BYTES,
        MAX_PDF_PAGES,
        MAX_PDF_DPI,
    )
    route_paths = sorted({route.path for route in app.routes})
    logger.info("OCR routes: %s", ", ".join(route_paths))
    provider = _get_correction_provider(None)
    if provider.name() == "noop":
        logger.info("OCR correction provider disabled")
        yield
        return
    available, reason = _check_model_available_cached(provider, OCR_CORRECTION_MODEL, OCR_CORRECTION_TIMEOUT)
    if available:
        logger.info("OCR correction model is available", extra={"provider": provider.name(), "model": OCR_CORRECTION_MODEL})
    else:
        logger.warning("OCR correction model unavailable", extra={"provider": provider.name(), "model": OCR_CORRECTION_MODEL, "reason": reason})
    yield


app = FastAPI(
    title="LokLingo OCR Service",
    version="2.0.0",
    lifespan=_log_startup_config,
)

# Restrict CORS to the trusted LAN hostname and localhost. The OCR service is
# LAN-exposed on port 8000, so a wildcard origin would let any website on the
# network issue cross-origin requests. Same-origin calls through the nginx
# proxy (/ocr/) are unaffected.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://promaxgb10-6116:3000",
        "http://promaxgb10-6116:13000",
        "http://localhost:3000",
        "http://localhost:13000",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:13000",
    ],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-API-Token", "X-Internal-Token", "X-Request-Id"],
)

# ---------------------------------------------------------------------------
# Language mapping: frontend lang codes → PaddleOCR engine codes
# "ch" supports Chinese + English and most Latin scripts with mixed content.
# For pure Latin-script languages without a dedicated PaddleOCR model,
# "en" gives the best results.
# ---------------------------------------------------------------------------
LANG_MAP: dict[str, str] = {
    "auto":  "ch",      # ch model handles CJK + Latin well (best for unknown scripts)
    "en":    "en",
    "de":    "german",
    "fr":    "french",
    "es":    "es",
    "hi":    "hi",
    "ur":    "arabic",  # Urdu uses Arabic script
    "ar":    "arabic",
    # Bengali has NO official PaddleOCR recognition model (open request:
    # PaddleOCR discussion #17751). "hi" (Devanagari) is the closest available
    # approximation only — enable the VLM/Surya fallback for real bn coverage
    # (bn is in the default OCR_VLM_LANGS/OCR_SURYA_LANGS).
    "bn":    "hi",
    "zh":    "ch",
    "ja":    "japan",
    "ko":    "korean",
    "ru":    "ru",
    "pt":    "pt",
    "it":    "it",
    "nl":    "dutch",
    "tr":    "turkish",
    "pl":    "polish",
    "vi":    "vi",
}

# Cache PaddleOCR instances keyed by paddle_lang to avoid re-loading models
_ocr_cache: dict[str, PaddleOCR] = {}
_cache_lock = threading.Lock()
_inference_lock = threading.Lock()


def _build_ocr_engine(paddle_lang: str) -> PaddleOCR:
    """Construct PaddleOCR with backwards/forwards-compatible kwargs."""
    kwargs = {
        "use_angle_cls": True,  # auto-correct rotated text
        "lang": paddle_lang,
        "show_log": False,
        "use_gpu": False,
        "rec_batch_num": 6,     # process multiple lines at once
        "det_limit_side_len": _get_env_int("OCR_DET_LIMIT_SIDE_LEN", 1280),
        "det_limit_type": "max",
        "use_doc_unwarping": os.getenv("OCR_DOC_UNWARPING", "false").strip().lower() in {"1", "true", "yes", "on"},
        "use_doc_orientation_classify": os.getenv("OCR_DOC_ORIENTATION_CLASSIFY", "false").strip().lower() in {"1", "true", "yes", "on"},
    }
    while True:
        try:
            return PaddleOCR(**kwargs)
        except ValueError as exc:
            # PaddleOCR >=3 may reject legacy args (e.g., use_gpu/show_log).
            msg = str(exc)
            if "Unknown argument:" not in msg:
                raise
            bad_arg = msg.split("Unknown argument:", 1)[1].strip().split()[0]
            if bad_arg not in kwargs:
                raise
            logger.warning("PaddleOCR arg %s unsupported; retrying without it", bad_arg)
            kwargs.pop(bad_arg)


def get_ocr(lang: str) -> PaddleOCR:
    """Return a cached PaddleOCR instance for the given language."""
    paddle_lang = LANG_MAP.get(lang.lower(), "ch")
    with _cache_lock:
        if paddle_lang not in _ocr_cache:
            logger.info("Initialising PaddleOCR engine: lang=%s", paddle_lang)
            _ocr_cache[paddle_lang] = _build_ocr_engine(paddle_lang)
    return _ocr_cache[paddle_lang]


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

LangField = Annotated[
    str,
    Field(default="auto", description="Language hint — ISO 639-1 code or 'auto'"),
]


class TextBlock(BaseModel):
    text: str
    confidence: float = Field(ge=0.0, le=1.0)
    reading_order: int = Field(default=0, ge=0, description="1-based reading order within the page")
    bbox: list[float] = Field(
        description="Axis-aligned bounding box [x1, y1, x2, y2]",
        min_length=4,
        max_length=4,
    )
    region_class: str = Field(default="body", description="Layout region type: title|heading|body|caption|table|code|annotation|form_field")
    hierarchy_level: int = Field(default=0, ge=0, description="Heading depth: 0=body, 1=title, 2=heading, 3=subheading")
    column_id: int = Field(default=0, ge=0, description="0-based column index in multi-column layouts")


class OCRImageRequest(BaseModel):
    image_b64: str = Field(description="Base64-encoded image (PNG, JPEG, BMP, TIFF, …)")
    mime_type: str = Field(default="image/png")
    lang: LangField = "auto"  # type: ignore[assignment]
    min_confidence: float = Field(default=OCR_MIN_CONFIDENCE, ge=0.0, le=1.0)
    engine: str = Field(default="paddle", description="OCR engine: paddle|unlimited|auto")
    export_json_path: str | None = Field(default=None, description="Optional path for exporting the OCR JSON payload")
    debug_output_dir: str | None = Field(default=None, description="Optional directory for debug overlay images")
    mode: str = Field(default="overlay", description="Processing mode hint: overlay/layout/ocr_only")
    ocr_correction_enabled: bool | None = Field(default=None, description="Optional override for AI OCR correction")
    ocr_correction_model: str | None = Field(default=None, description="Optional override for correction model")
    visual_diff_mode: bool = Field(default=False, description="When true, include raw and corrected OCR in response")


class OCRImageResponse(BaseModel):
    text: str = Field(description="Full extracted text (lines joined by newline)")
    confidence: float = Field(description="Average confidence across all detected blocks")
    blocks: list[TextBlock] = Field(description="Per-line text blocks with bounding boxes")
    debug_image_path: str | None = Field(default=None, description="Optional path to the rendered debug overlay")
    exported_json_path: str | None = Field(default=None, description="Optional path to the exported JSON payload")
    raw_text: str | None = Field(default=None, description="Raw OCR text before AI correction")
    correction_diff: str | None = Field(default=None, description="Unified diff (raw -> corrected) for visual diff mode")
    correction: dict[str, Any] | None = Field(default=None, description="AI OCR correction metadata")
    engine: str | None = Field(default=None, description="OCR engine used for this response")
    engine_version: str | None = Field(default=None, description="Engine/model version used for this response")
    fallback_from: str | None = Field(default=None, description="Engine that failed before the used fallback")
    warnings: list[str] | None = Field(default=None, description="Non-fatal OCR warnings")


class OCRPdfRequest(BaseModel):
    pdf_b64: str | None = Field(default=None, description="Base64-encoded PDF file")
    file_path: str | None = Field(default=None, description="Absolute path to a shared PDF file")
    lang: LangField = "auto"  # type: ignore[assignment]
    dpi: int = Field(default=200, ge=72, le=400, description="Rendering DPI for each page — clamped to MAX_PDF_DPI at runtime")
    engine: str = Field(default="paddle", description="OCR engine: paddle|unlimited|auto")
    min_confidence: float = Field(default=OCR_MIN_CONFIDENCE, ge=0.0, le=1.0)
    export_json_path: str | None = Field(default=None, description="Optional path for exporting the OCR JSON payload")
    debug_output_dir: str | None = Field(default=None, description="Optional directory for debug overlay images")
    mode: str = Field(default="overlay", description="Processing mode hint: overlay/layout/ocr_only")
    ocr_correction_enabled: bool | None = Field(default=None, description="Optional override for AI OCR correction")
    ocr_correction_model: str | None = Field(default=None, description="Optional override for correction model")
    visual_diff_mode: bool = Field(default=False, description="When true, include raw and corrected OCR in response")


class PageResult(BaseModel):
    page_number: int
    text: str
    confidence: float
    blocks: list[TextBlock]
    debug_image_path: str | None = Field(default=None, description="Optional path to the rendered debug overlay for this page")
    raw_text: str | None = Field(default=None, description="Raw OCR text before AI correction")
    correction_diff: str | None = Field(default=None, description="Unified diff for this page")
    correction: dict[str, Any] | None = Field(default=None, description="AI OCR correction metadata for this page")
    engine: str | None = Field(default=None, description="OCR engine used for this page")
    quality: dict[str, Any] | None = Field(default=None, description="OCR quality metadata")


class OCRPdfResponse(BaseModel):
    text: str = Field(description="Full extracted text across all pages")
    confidence: float
    pages: list[PageResult]
    exported_json_path: str | None = Field(default=None, description="Optional path to the exported JSON payload")
    raw_text: str | None = Field(default=None, description="Raw OCR text before AI correction")
    correction_diff: str | None = Field(default=None, description="Unified diff (raw -> corrected) across all pages")
    correction: dict[str, Any] | None = Field(default=None, description="Aggregate AI OCR correction metadata")
    engine: str | None = Field(default=None, description="OCR engine used for this response")
    engine_version: str | None = Field(default=None, description="Engine/model version used for this response")
    fallback_from: str | None = Field(default=None, description="Engine that failed before the used fallback")
    warnings: list[str] | None = Field(default=None, description="Non-fatal OCR warnings")


@dataclass
class CorrectionStats:
    applied: bool = False
    model: str = ""
    latency_ms: float = 0.0
    changed_characters: int = 0
    confidence_delta: float = 0.0
    corrected_blocks: int = 0
    considered_blocks: int = 0
    retries: int = 0
    rejected_lines: int = 0
    reason: str = ""


@dataclass
class CorrectionState:
    calls_total: int = 0
    applied_total: int = 0
    failures_total: int = 0
    latency_ms_total: float = 0.0
    changed_characters_total: int = 0
    confidence_delta_total: float = 0.0


class OCRCorrectionProvider(Protocol):
    def name(self) -> str: ...
    def check_model_available(self, model: str, timeout_sec: int) -> tuple[bool, str]: ...
    def correct_chunk(
        self,
        *,
        model: str,
        prompt: str,
        image: Image.Image,
        timeout_sec: int,
        max_retries: int,
    ) -> tuple[list[str] | None, int, str | None]: ...


_correction_state = CorrectionState()
_correction_state_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _ocr_pil_image(image: Image.Image, lang: str, source_dpi: int | None = None, min_confidence: float | None = None) -> list[TextBlock]:
    """Run PaddleOCR with preprocessing fallback and return reading-ordered blocks."""
    threshold = OCR_MIN_CONFIDENCE if min_confidence is None else min_confidence
    variants = _preprocess_variants(image.convert("RGB"), source_dpi)

    best_blocks: list[TextBlock] = []
    best_confidence = -1.0
    best_stage = ""
    initial_stage = ""

    for stage, candidate in variants:
        if not initial_stage:
            initial_stage = stage
        blocks = _ocr_pil_image_once(candidate, lang)
        if not blocks:
            continue

        ordered_blocks = _assign_reading_order_with_layout(blocks, image.width, image.height, lang=lang)
        _, confidence = _summarise(ordered_blocks)
        if confidence > best_confidence:
            best_blocks = ordered_blocks
            best_confidence = confidence
            best_stage = stage

        if confidence >= threshold:
            if stage != initial_stage:
                logger.info(
                    "ocr_preprocess_fallback_succeeded",
                    extra={"lang": lang, "stage": stage, "confidence": confidence, "threshold": threshold},
                )
            return ordered_blocks

    if best_confidence >= 0:
        if best_confidence < threshold:
            logger.warning(
                "ocr_low_confidence_fallback",
                extra={"lang": lang, "stage": best_stage, "confidence": best_confidence, "threshold": threshold},
            )
        # Middle tier: Surya multilingual engine (real geometry, cheaper than VLM)
        if _should_surya_fallback(lang, best_confidence):
            surya_blocks = _surya_ocr_image(image, lang)
            if surya_blocks:
                if OCR_ENSEMBLE_ENABLED and best_blocks:
                    merged = _ensemble_merge(best_blocks, surya_blocks)
                    logger.info(
                        "ocr_ensemble_merged",
                        extra={"lang": lang, "paddle_blocks": len(best_blocks), "surya_blocks": len(surya_blocks), "merged_blocks": len(merged)},
                    )
                    return merged
                logger.info(
                    "surya_ocr_fallback_succeeded",
                    extra={"lang": lang, "paddle_confidence": best_confidence, "blocks": len(surya_blocks)},
                )
                return surya_blocks
        if _should_vlm_fallback(lang, best_confidence):
            vlm_text = _vlm_ocr_image(image, lang)
            if vlm_text:
                vlm_blocks = _vlm_text_to_blocks(vlm_text, image, lang)
                if vlm_blocks:
                    logger.info(
                        "vlm_ocr_fallback_succeeded",
                        extra={"lang": lang, "model": OCR_VLM_MODEL, "paddle_confidence": best_confidence, "lines": len(vlm_blocks)},
                    )
                    return vlm_blocks
            logger.warning(
                "vlm_ocr_fallback_failed_using_paddle",
                extra={"lang": lang, "model": OCR_VLM_MODEL, "paddle_confidence": best_confidence},
            )
        return best_blocks
    # PaddleOCR produced nothing at all — try Surya, then the VLM as a last resort.
    if _should_surya_fallback(lang, best_confidence):
        surya_blocks = _surya_ocr_image(image, lang)
        if surya_blocks:
            logger.info("surya_ocr_fallback_succeeded", extra={"lang": lang, "blocks": len(surya_blocks)})
            return surya_blocks
    if _should_vlm_fallback(lang, best_confidence):
        vlm_text = _vlm_ocr_image(image, lang)
        if vlm_text:
            vlm_blocks = _vlm_text_to_blocks(vlm_text, image, lang)
            if vlm_blocks:
                logger.info(
                    "vlm_ocr_fallback_succeeded",
                    extra={"lang": lang, "model": OCR_VLM_MODEL, "paddle_confidence": best_confidence, "lines": len(vlm_blocks)},
                )
                return vlm_blocks
    return []


def _ocr_pil_image_once(image: Image.Image, lang: str) -> list[TextBlock]:
    """Run PaddleOCR on a PIL Image and return structured TextBlock list."""
    img_array = np.array(image.convert("RGB"))
    with _inference_lock:
        ocr = get_ocr(lang)
        try:
            result = ocr.ocr(img_array, cls=True)
        except TypeError as exc:
            if "unexpected keyword argument 'cls'" not in str(exc):
                raise
            logger.warning("PaddleOCR ocr() does not accept cls kwarg; retrying without it")
            result = ocr.ocr(img_array)

    def _to_bbox(poly: Any) -> list[float]:
        xs: list[float] = []
        ys: list[float] = []
        if poly is None:
            return [0.0, 0.0, 0.0, 0.0]
        for pt in poly:
            try:
                xs.append(float(pt[0]))
                ys.append(float(pt[1]))
            except Exception:
                continue
        if not xs or not ys:
            return [0.0, 0.0, 0.0, 0.0]
        return [min(xs), min(ys), max(xs), max(ys)]

    blocks: list[TextBlock] = []
    for page in result or []:
        # PaddleOCR v3 pipeline output shape: dict-like OCRResult with
        # arrays in dt_polys + rec_texts + rec_scores.
        if isinstance(page, Mapping) or (hasattr(page, "get") and hasattr(page, "keys")):
            texts = page.get("rec_texts") or []
            scores = page.get("rec_scores") or []
            polys = page.get("dt_polys") or page.get("rec_polys") or []
            count = min(len(texts), len(scores), len(polys))
            for i in range(count):
                text = str(texts[i])
                conf = float(scores[i])
                bbox = _to_bbox(polys[i])
                blocks.append(
                    TextBlock(
                        text=text,
                        confidence=round(conf, 4),
                        bbox=bbox,
                    )
                )
            continue

        # PaddleOCR v2 legacy output shape: list of line tuples.
        for line in page or []:
            if not isinstance(line, (list, tuple)):
                continue

            bbox_raw: Any
            text: Any
            conf: Any
            if len(line) >= 2 and isinstance(line[1], (list, tuple)) and len(line[1]) >= 2:
                bbox_raw = line[0]
                text = line[1][0]
                conf = line[1][1]
            elif len(line) >= 3:
                bbox_raw = line[0]
                text = line[1]
                conf = line[2]
            else:
                continue

            bbox = _to_bbox(bbox_raw)
            blocks.append(
                TextBlock(
                    text=str(text),
                    confidence=round(float(conf), 4),
                    bbox=bbox,
                )
            )
    return blocks


def _summarise(blocks: list[TextBlock]) -> tuple[str, float]:
    """Return (joined_text, average_confidence) from a block list."""
    if not blocks:
        return "", 0.0
    text = "\n".join(b.text for b in blocks)
    avg_conf = sum(b.confidence for b in blocks) / len(blocks)
    return text, round(avg_conf, 4)


# ---------------------------------------------------------------------------
# VLM OCR fallback (Arabic-script languages)
# ---------------------------------------------------------------------------

def _should_vlm_fallback(lang: str, best_confidence: float) -> bool:
    """Gate for the VLM OCR fallback: enabled, eligible language, local Ollama,
    and PaddleOCR's best result still below the VLM confidence threshold."""
    if not OCR_VLM_FALLBACK_ENABLED:
        return False
    if (lang or "").strip().lower() not in OCR_VLM_LANGS:
        return False
    if not _is_local_ollama_url(OLLAMA_BASE_URL):
        logger.warning("VLM OCR fallback disabled because OLLAMA_BASE_URL is not local: %s", OLLAMA_BASE_URL)
        return False
    return best_confidence < OCR_VLM_CONFIDENCE_THRESHOLD


def _build_vlm_ocr_prompt(lang: str) -> str:
    lang_name = _LANG_NAMES.get((lang or "").strip().lower(), "Arabic")
    return (
        f"Transcribe ALL text visible in this image. The document is primarily {lang_name}.\n"
        "Rules:\n"
        "1) Output plain text only — no commentary, no markdown fences, no JSON.\n"
        "2) One line of text per output line, in natural reading order.\n"
        "3) Preserve the original script exactly; never translate or transliterate.\n"
        "4) If a word is illegible, make your best guess from context rather than skipping it.\n"
    )


def _vlm_ocr_image(image: Image.Image, lang: str) -> str | None:
    """Re-OCR a full page image with the local VLM via Ollama /api/generate.

    Returns the transcribed text, or None on any failure (caller falls back to
    the best PaddleOCR result). Mirrors OllamaCorrectionProvider's HTTP pattern:
    base64 PNG, temperature 0, one retry.
    """
    available, reason = _check_model_available_cached(_ollama_correction_provider, OCR_VLM_MODEL, OCR_VLM_TIMEOUT)
    if not available:
        logger.warning("vlm_ocr_model_unavailable: %s", reason)
        return None

    image_bytes = io.BytesIO()
    image.convert("RGB").save(image_bytes, format="PNG")
    encoded_image = base64.b64encode(image_bytes.getvalue()).decode("ascii")
    endpoint = f"{OLLAMA_BASE_URL.rstrip('/')}/api/generate"
    payload = {
        "model": OCR_VLM_MODEL,
        "prompt": _build_vlm_ocr_prompt(lang),
        "stream": False,
        "images": [encoded_image],
        "options": {
            "temperature": 0,
            "top_p": 0.2,
            "num_predict": 4096,
        },
    }

    last_error = ""
    for attempt in range(2):
        req = urllib_request.Request(
            endpoint,
            method="POST",
            headers={"Content-Type": "application/json"},
            data=json.dumps(payload).encode("utf-8"),
        )
        try:
            with urllib_request.urlopen(req, timeout=max(1, OCR_VLM_TIMEOUT)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_error = str(exc)
            continue
        answer = str(data.get("response") or "").strip()
        if not answer:
            last_error = "empty response from ollama"
            continue
        # Strip accidental markdown fences some VLM builds emit.
        if answer.startswith("```"):
            parts = answer.split("```")
            if len(parts) >= 3:
                answer = parts[1].strip()
        if answer:
            return answer
        last_error = "empty transcription after cleaning"

    logger.warning("vlm_ocr_failed: %s", last_error)
    return None


def _vlm_text_to_blocks(text: str, image: Image.Image, lang: str) -> list[TextBlock]:
    """Convert VLM plain-text output into TextBlocks.

    The VLM returns no geometry, so each line gets a full-width pseudo-bbox
    with an evenly estimated row height; reading order is then assigned by the
    standard layout pass (which applies RTL ordering for Arabic-script langs).
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    width = float(max(1, image.width))
    row_height = float(max(1, image.height)) / len(lines)
    blocks = [
        TextBlock(
            text=line,
            confidence=OCR_VLM_BLOCK_CONFIDENCE,
            bbox=[0.0, round(idx * row_height, 2), width, round((idx + 1) * row_height, 2)],
        )
        for idx, line in enumerate(lines)
    ]
    return _assign_reading_order_with_layout(blocks, image.width, image.height, lang=lang)


# ---------------------------------------------------------------------------
# Surya OCR engine (optional, lazy-loaded)
# ---------------------------------------------------------------------------

_surya_predictor: Any = None
_surya_lock = threading.Lock()
_surya_available: bool | None = None


def _get_surya_predictor() -> Any:
    """Return a cached Surya RecognitionPredictor, or None if unavailable.

    Lazy import keeps the OCR image lean when Surya is not installed/enabled.
    """
    global _surya_predictor, _surya_available
    if _surya_available is False:
        return None
    with _surya_lock:
        if _surya_predictor is not None:
            return _surya_predictor
        try:
            from surya.inference import SuryaInferenceManager  # type: ignore
            from surya.recognition import RecognitionPredictor  # type: ignore
            manager = SuryaInferenceManager()
            _surya_predictor = RecognitionPredictor(manager)
            _surya_available = True
            logger.info("Surya OCR engine initialised")
            return _surya_predictor
        except Exception as exc:
            _surya_available = False
            logger.warning("Surya OCR unavailable: %s", exc)
            return None


def _should_surya_fallback(lang: str, best_confidence: float) -> bool:
    if not OCR_SURYA_ENABLED:
        return False
    if (lang or "").strip().lower() not in OCR_SURYA_LANGS:
        return False
    return best_confidence < OCR_SURYA_CONFIDENCE_THRESHOLD


def _surya_ocr_image(image: Image.Image, lang: str) -> list[TextBlock] | None:
    """Run Surya full-page OCR. Returns TextBlocks with real geometry, or None
    on any failure (caller falls back to the next tier)."""
    predictor = _get_surya_predictor()
    if predictor is None:
        return None
    try:
        results = predictor([image.convert("RGB")], full_page=True)
    except Exception as exc:
        logger.warning("surya_ocr_failed: %s", exc)
        return None
    if not results:
        return None

    page = results[0]
    raw_blocks = getattr(page, "blocks", None) or []
    blocks: list[TextBlock] = []
    for raw in raw_blocks:
        text = ""
        for attr in ("text", "html", "label"):
            value = getattr(raw, attr, None)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
        if not text:
            continue
        bbox_raw = getattr(raw, "bbox", None) or getattr(raw, "polygon", None)
        if bbox_raw and len(bbox_raw) >= 4:
            flat = [float(v) for v in bbox_raw[:4]]
            bbox = flat
        else:
            bbox = [0.0, 0.0, float(image.width), float(image.height)]
        conf_raw = getattr(raw, "confidence", None)
        try:
            conf = float(conf_raw) if conf_raw is not None else 0.80
        except (TypeError, ValueError):
            conf = 0.80
        blocks.append(TextBlock(text=text, confidence=round(min(1.0, max(0.0, conf)), 4), bbox=bbox))

    if not blocks:
        return None
    return _assign_reading_order_with_layout(blocks, image.width, image.height, lang=lang)


# ---------------------------------------------------------------------------
# Ensemble reconciliation (PaddleOCR × Surya)
# ---------------------------------------------------------------------------

def _bbox_iou(a: list[float], b: list[float]) -> float:
    """Intersection-over-union for two [x1, y1, x2, y2] boxes."""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    if inter <= 0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _ensemble_merge(paddle_blocks: list[TextBlock], engine_blocks: list[TextBlock]) -> list[TextBlock]:
    """Merge two block lists by bbox overlap; higher-confidence text wins.

    Unmatched blocks from both engines are kept. Reading order is reassigned
    by position (top-to-bottom, left-to-right) since the merged set may mix
    engines; callers needing RTL ordering should re-run the layout pass.
    """
    matched_engine: set[int] = set()
    merged: list[TextBlock] = []
    for p_block in paddle_blocks:
        best_idx = -1
        best_iou = 0.0
        for idx, e_block in enumerate(engine_blocks):
            if idx in matched_engine:
                continue
            iou = _bbox_iou(p_block.bbox, e_block.bbox)
            if iou > best_iou:
                best_iou = iou
                best_idx = idx
        if best_idx >= 0 and best_iou >= OCR_ENSEMBLE_IOU_THRESHOLD:
            matched_engine.add(best_idx)
            e_block = engine_blocks[best_idx]
            winner = e_block if e_block.confidence > p_block.confidence else p_block
            merged.append(winner)
        else:
            merged.append(p_block)
    for idx, e_block in enumerate(engine_blocks):
        if idx not in matched_engine:
            merged.append(e_block)
    merged.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
    return [
        block.model_copy(update={"reading_order": order})
        for order, block in enumerate(merged, start=1)
    ]


def _normalize_image_dpi(image: Image.Image, source_dpi: int | None, target_dpi: int) -> Image.Image:
    if source_dpi is None or source_dpi <= 0 or target_dpi <= 0:
        return image.copy()
    if source_dpi == target_dpi:
        return image.copy()

    scale = target_dpi / float(source_dpi)
    width = max(1, int(round(image.width * scale)))
    height = max(1, int(round(image.height * scale)))
    if width == image.width and height == image.height:
        return image.copy()
    return image.resize((width, height), _RESAMPLE_LANCZOS)


def _denoise_image(image: Image.Image) -> Image.Image:
    return image.convert("RGB").filter(ImageFilter.MedianFilter(size=3))


def _projection_score(image: Image.Image) -> float:
    gray = image.convert("L")
    pixels = gray.load()
    width, height = gray.size
    if width <= 0 or height <= 0:
        return 0.0

    row_scores: list[float] = []
    for y in range(height):
        dark = 0
        for x in range(width):
            if pixels[x, y] < 200:
                dark += 1
        row_scores.append(float(dark))
    if not row_scores:
        return 0.0

    mean = sum(row_scores) / len(row_scores)
    return sum((value - mean) ** 2 for value in row_scores) / len(row_scores)


def _estimate_skew_angle(image: Image.Image) -> float:
    preview = image.convert("L")
    preview.thumbnail((1200, 1200), _RESAMPLE_LANCZOS)
    best_angle = 0.0
    best_score = 0.0
    for angle in range(-5, 6):
        rotated = preview.rotate(angle, expand=True, fillcolor=255)
        score = _projection_score(rotated)
        if score > best_score:
            best_score = score
            best_angle = float(angle)
    return best_angle


def _deskew_image(image: Image.Image) -> Image.Image:
    angle = _estimate_skew_angle(image)
    if abs(angle) < 0.5:
        return image.copy()
    return image.rotate(-angle, expand=True, fillcolor="white", resample=_RESAMPLE_LANCZOS)


def _adaptive_threshold_image(image: Image.Image, window_size: int = 31, offset: int = 12) -> Image.Image:
    gray = ImageOps.autocontrast(image.convert("L"))
    width, height = gray.size
    if width <= 0 or height <= 0:
        return gray

    window_size = max(3, min(window_size if window_size % 2 == 1 else window_size + 1, min(width, height)))
    if window_size % 2 == 0:
        window_size -= 1
    if window_size < 3:
        return gray.point(lambda value: 255 if value > 127 else 0)

    blurred = gray.filter(ImageFilter.BoxBlur(max(1, window_size // 2)))
    src = gray.load()
    ref = blurred.load()
    output = Image.new("L", gray.size, 255)
    dst = output.load()

    for y in range(height):
        for x in range(width):
            threshold = max(0, min(255, ref[x, y] - offset))
            dst[x, y] = 0 if src[x, y] < threshold else 255
    return output


def _preprocess_variants(image: Image.Image, source_dpi: int | None) -> Iterator[tuple[str, Image.Image]]:
    normalized = _normalize_image_dpi(image, source_dpi, OCR_TARGET_DPI)
    yield "normalized", normalized
    denoised = _denoise_image(normalized)
    yield "denoised", denoised
    deskewed = _deskew_image(denoised)
    yield "deskewed", deskewed
    thresholded = _adaptive_threshold_image(deskewed)
    yield "adaptive_threshold", thresholded


def _assign_reading_order(blocks: list[TextBlock]) -> list[TextBlock]:
    ordered: list[TextBlock] = []
    for index, block in enumerate(blocks, start=1):
        ordered.append(block.model_copy(update={"reading_order": index}))
    return ordered


# Scripts read right-to-left: column order and within-row block order are
# mirrored for these languages (PaddleOCR emits geometry in image space, so
# without this, Arabic/Urdu pages come out in LTR order — see SO #79540177).
RTL_LANGS: frozenset[str] = frozenset({"ar", "ur", "fa", "he", "ps", "sd", "ug"})


def _is_rtl_lang(lang: str) -> bool:
    return (lang or "").strip().lower() in RTL_LANGS


# ---------------------------------------------------------------------------
# Layout analysis: column detection, region classification, reading order
# ---------------------------------------------------------------------------

def _detect_columns(blocks: list[TextBlock], image_width: int = 0) -> list[int]:
    """Detect multi-column layout and assign 0-based column IDs to each block.

    Uses horizontal gap analysis: if a consistent vertical gap exists between
    two groups of blocks, they are treated as separate columns.  Returns a list
    of column IDs aligned with `blocks`.
    """
    if not blocks:
        return []

    # Collect x-center positions
    centers = []
    for b in blocks:
        x1, y1, x2, y2 = b.bbox
        centers.append((x1 + x2) / 2.0)

    if image_width <= 0:
        image_width = max(b.bbox[2] for b in blocks)

    # Sort unique x-center positions to find gaps
    sorted_centers = sorted(set(centers))
    if len(sorted_centers) < 2:
        return [0] * len(blocks)

    # Detect large x-gaps that separate column groups (gap > 8% of image width)
    gap_threshold = max(20.0, image_width * 0.08)
    column_breaks: list[float] = []  # x-values where a new column starts
    for i in range(1, len(sorted_centers)):
        if sorted_centers[i] - sorted_centers[i - 1] >= gap_threshold:
            column_breaks.append((sorted_centers[i - 1] + sorted_centers[i]) / 2.0)

    if not column_breaks:
        return [0] * len(blocks)

    col_ids = []
    for b in blocks:
        x_center = (b.bbox[0] + b.bbox[2]) / 2.0
        col = 0
        for break_x in column_breaks:
            if x_center > break_x:
                col += 1
        col_ids.append(col)
    return col_ids


def _classify_region(block: TextBlock, all_blocks: list[TextBlock], image_width: int = 0, image_height: int = 0) -> tuple[str, int]:
    """Classify a block into a layout region type and hierarchy level.

    Returns (region_class, hierarchy_level).

    region_class: title | heading | body | caption | table | code | annotation | form_field
    hierarchy_level: 0=body, 1=title, 2=heading, 3=subheading
    """
    x1, y1, x2, y2 = block.bbox
    width = x2 - x1
    height = y2 - y1
    text = block.text.strip()
    char_count = len(text)

    # Effective image dimensions from all blocks when not provided
    if image_width <= 0 and all_blocks:
        image_width = max(b.bbox[2] for b in all_blocks)
    if image_height <= 0 and all_blocks:
        image_height = max(b.bbox[3] for b in all_blocks)

    if image_width <= 0:
        image_width = 1000
    if image_height <= 0:
        image_height = 1000

    # Relative metrics
    rel_width = width / image_width if image_width > 0 else 0.0
    rel_height = height / image_height if image_height > 0 else 0.0
    rel_y = y1 / image_height if image_height > 0 else 0.0
    font_size_est = height  # approximate: single-line blocks have height ≈ font size

    # Compute median font size across all blocks for comparison
    if all_blocks:
        single_line_heights = [
            b.bbox[3] - b.bbox[1]
            for b in all_blocks
            if len(b.text.strip()) > 0
        ]
        if single_line_heights:
            sorted_h = sorted(single_line_heights)
            median_font = sorted_h[len(sorted_h) // 2]
        else:
            median_font = font_size_est
    else:
        median_font = font_size_est

    # Monospace / code detection: only digits, punctuation, consistent char widths
    import re as _re
    _code_pattern = _re.compile(r"^[\w\s\.\,\;\:\!\?\(\)\[\]\{\}\=\+\-\*/\\\|#@&%^<>~`\"\']+$")
    if char_count >= 3 and char_count <= 120:
        has_code_tokens = bool(_re.search(r'[=(){}\[\];]', text)) or text.startswith("//") or text.startswith("#")
        if has_code_tokens and _code_pattern.match(text):
            return "code", 0

    # Form field: short text ending in colon or followed by blank space
    if char_count <= 40 and (text.endswith(":") or text.endswith("：")):
        return "form_field", 0

    # Annotation: very small text, bottom or margin area
    if rel_height < 0.015 and rel_y > 0.85:
        return "annotation", 0

    # Caption: short, near bottom, low contrast relative to median
    if char_count <= 80 and rel_y > 0.75 and font_size_est <= median_font * 0.85:
        return "caption", 0

    # Table: short, very wide, or text consists of mostly numbers/delimiters
    if rel_width > 0.7 and char_count <= 60:
        digit_ratio = sum(1 for c in text if c.isdigit() or c in ".,|%") / max(1, char_count)
        if digit_ratio > 0.4:
            return "table", 0

    # Title: large font, spans most of width, near top, short text
    is_large = font_size_est >= median_font * 1.6
    is_near_top = rel_y < 0.25
    is_wide = rel_width > 0.4
    is_short = char_count <= 120

    if is_large and is_near_top and is_wide and is_short:
        return "title", 1

    # Heading: moderately large font, short text, wider than median
    is_heading_size = font_size_est >= median_font * 1.3
    if is_heading_size and is_short and is_wide:
        if is_near_top:
            return "heading", 2
        return "heading", 2

    # Sub-heading: slightly larger than body, shorter than full width
    if font_size_est >= median_font * 1.1 and char_count <= 80:
        return "heading", 3

    # Default: body text
    return "body", 0


def _assign_reading_order_with_layout(blocks: list[TextBlock], image_width: int = 0, image_height: int = 0, lang: str = "") -> list[TextBlock]:
    """Assign reading_order, region_class, hierarchy_level and column_id.

    Reading order:
    1. Detect columns using x-gap analysis.
    2. Within each column, sort top-to-bottom then left-to-right
       (right-to-left within a row for RTL scripts such as Arabic/Urdu).
    3. Columns are read left-to-right across the page
       (right-to-left for RTL scripts).
    """
    if not blocks:
        return []

    rtl = _is_rtl_lang(lang)

    # Assign column IDs
    col_ids = _detect_columns(blocks, image_width)

    # Classify regions
    classified: list[tuple[TextBlock, int]] = []
    for b, col_id in zip(blocks, col_ids):
        region_class, hierarchy_level = _classify_region(b, blocks, image_width, image_height)
        updated = b.model_copy(update={
            "region_class": region_class,
            "hierarchy_level": hierarchy_level,
            "column_id": col_id,
        })
        classified.append((updated, col_id))

    # Group by column, sort within each column top-to-bottom then left-to-right
    num_columns = max(col_ids) + 1 if col_ids else 1
    columns: list[list[tuple[TextBlock, int]]] = [[] for _ in range(num_columns)]
    for item, col_id in classified:
        columns[col_id].append((item, col_id))

    # Sort each column by y1 (top); within a visual row, LTR scripts go
    # left-to-right (x1 ascending), RTL scripts right-to-left (x1 descending).
    # Blocks are clustered into rows when their vertical spans overlap.
    def _sort_column(col: list[tuple[TextBlock, int]]) -> None:
        col.sort(key=lambda t: (t[0].bbox[1], -t[0].bbox[0] if rtl else t[0].bbox[0]))
        if not rtl:
            return
        # Row-cluster pass: group blocks whose y-spans overlap, then order each
        # row strictly right-to-left so mixed-height blocks on one visual line
        # keep correct RTL sequence.
        rows: list[list[tuple[TextBlock, int]]] = []
        for item in col:
            y1, y2 = item[0].bbox[1], item[0].bbox[3]
            placed = False
            for row in rows:
                ry1 = min(r[0].bbox[1] for r in row)
                ry2 = max(r[0].bbox[3] for r in row)
                if min(y2, ry2) - max(y1, ry1) > 0:
                    row.append(item)
                    placed = True
                    break
            if not placed:
                rows.append([item])
        rows.sort(key=lambda row: min(r[0].bbox[1] for r in row))
        for row in rows:
            row.sort(key=lambda t: -t[0].bbox[0])
        col[:] = [item for row in rows for item in row]

    for col in columns:
        _sort_column(col)

    # Flatten columns to get global reading order; RTL pages read columns
    # right-to-left (highest column id first).
    if rtl:
        columns.reverse()

    ordered: list[TextBlock] = []
    order_counter = 1
    for col in columns:
        for item, _ in col:
            ordered.append(item.model_copy(update={"reading_order": order_counter}))
            order_counter += 1

    return ordered


def _extract_image_dpi(image: Image.Image) -> int | None:
    dpi = image.info.get("dpi")
    if isinstance(dpi, tuple) and dpi:
        try:
            candidate = int(round(dpi[0]))
        except Exception:
            return None
        return candidate if candidate > 0 else None
    if isinstance(dpi, (int, float)):
        candidate = int(round(dpi))
        return candidate if candidate > 0 else None
    return None


def _ensure_parent_dir(file_path: str) -> None:
    parent = os.path.dirname(file_path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _render_debug_overlay(image: Image.Image, blocks: list[TextBlock]) -> Image.Image:
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None

    palette = ["#ff4d4d", "#4da6ff", "#00b894", "#e17055", "#6c5ce7"]
    for index, block in enumerate(blocks, start=1):
        if len(block.bbox) != 4:
            continue
        x1, y1, x2, y2 = (int(round(v)) for v in block.bbox)
        color = palette[(index - 1) % len(palette)]
        draw.rectangle([x1, y1, x2, y2], outline=color, width=3)
        label = f"{block.reading_order}:{block.confidence:.2f}"
        label_y = max(0, y1 - 12)
        draw.rectangle([x1, label_y, x1 + max(28, len(label) * 6 + 8), label_y + 12], fill=color)
        if font is not None:
            draw.text((x1 + 3, label_y), label, fill="white", font=font)
    return canvas


def _write_debug_overlay(image: Image.Image, blocks: list[TextBlock], output_path: str) -> str:
    _ensure_parent_dir(output_path)
    overlay = _render_debug_overlay(image, blocks)
    overlay.save(output_path)
    return output_path


def _write_json_export(payload: BaseModel, output_path: str | None) -> str | None:
    if not output_path:
        return None
    _ensure_parent_dir(output_path)
    with open(output_path, "w", encoding="utf-8") as handle:
        handle.write(payload.model_dump_json(indent=2))
        handle.write("\n")
    return output_path


def _is_local_ollama_url(base_url: str) -> bool:
    try:
        parsed = urllib_parse.urlparse(base_url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1", "loklingo-ollama", "host.docker.internal"}:
        return True
    if host.startswith("10.") or host.startswith("192.168."):
        return True
    if host.startswith("172."):
        return True
    return False


class NoopCorrectionProvider:
    def name(self) -> str:
        return "noop"

    def check_model_available(self, model: str, timeout_sec: int) -> tuple[bool, str]:
        return False, "ocr correction disabled"

    def correct_chunk(
        self,
        *,
        model: str,
        prompt: str,
        image: Image.Image,
        timeout_sec: int,
        max_retries: int,
    ) -> tuple[list[str] | None, int, str | None]:
        return None, 0, "ocr correction disabled"


class OllamaCorrectionProvider:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def name(self) -> str:
        return "ollama"

    def check_model_available(self, model: str, timeout_sec: int) -> tuple[bool, str]:
        tags_url = f"{self.base_url}/api/tags"
        req = urllib_request.Request(tags_url, method="GET")
        try:
            with urllib_request.urlopen(req, timeout=max(1, timeout_sec)) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return False, f"failed to query Ollama tags: {exc}"
        models = payload.get("models") if isinstance(payload, dict) else []
        for item in models or []:
            name = ""
            if isinstance(item, dict):
                name = str(item.get("name") or "")
            if name == model or name.split(":", 1)[0] == model:
                return True, "ok"
        return False, f"model {model} not found in local Ollama registry"

    def correct_chunk(
        self,
        *,
        model: str,
        prompt: str,
        image: Image.Image,
        timeout_sec: int,
        max_retries: int,
    ) -> tuple[list[str] | None, int, str | None]:
        image_bytes = io.BytesIO()
        image.convert("RGB").save(image_bytes, format="PNG")
        encoded_image = base64.b64encode(image_bytes.getvalue()).decode("ascii")
        endpoint = f"{self.base_url}/api/generate"

        attempts = 0
        last_error = ""
        while attempts <= max_retries:
            attempts += 1
            payload = {
                "model": model,
                "prompt": prompt,
                "stream": False,
                "images": [encoded_image],
                "options": {
                    "temperature": 0,
                    "top_p": 0.2,
                    "num_predict": 1200,
                },
            }
            req = urllib_request.Request(
                endpoint,
                method="POST",
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload).encode("utf-8"),
            )
            try:
                with urllib_request.urlopen(req, timeout=max(1, timeout_sec)) as resp:
                    raw_body = resp.read().decode("utf-8")
            except (urllib_error.URLError, urllib_error.HTTPError, TimeoutError) as exc:
                last_error = str(exc)
                continue
            except Exception as exc:
                last_error = str(exc)
                continue

            try:
                data = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                last_error = f"invalid ollama json response: {exc}"
                continue

            answer = str(data.get("response") or "").strip()
            if answer == "":
                last_error = "empty response from ollama"
                continue

            cleaned = answer
            if "```" in cleaned:
                parts = cleaned.split("```")
                if len(parts) >= 2:
                    cleaned = parts[1]
                    if cleaned.lower().startswith("json"):
                        cleaned = cleaned[4:]
            cleaned = cleaned.strip()

            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                last_error = "ollama response is not valid JSON"
                continue
            lines = parsed.get("lines") if isinstance(parsed, dict) else None
            if not isinstance(lines, list):
                last_error = "ollama JSON response missing lines[]"
                continue
            normalized_lines = [str(line) for line in lines]
            return normalized_lines, attempts - 1, None

        return None, max(0, attempts - 1), last_error or "ollama correction failed"


_noop_correction_provider = NoopCorrectionProvider()
_ollama_correction_provider = OllamaCorrectionProvider(OLLAMA_BASE_URL)
_model_availability_cache: dict[str, tuple[bool, str, float]] = {}


def _get_correction_provider(enabled_override: bool | None) -> OCRCorrectionProvider:
    effective_enabled = OCR_CORRECTION_ENABLED if enabled_override is None else bool(enabled_override)
    if not effective_enabled:
        return _noop_correction_provider
    if not _is_local_ollama_url(OLLAMA_BASE_URL):
        logger.warning("OCR correction disabled because OLLAMA_BASE_URL is not local: %s", OLLAMA_BASE_URL)
        return _noop_correction_provider
    return _ollama_correction_provider


def _check_model_available_cached(provider: OCRCorrectionProvider, model: str, timeout_sec: int) -> tuple[bool, str]:
    now = time.time()
    cached = _model_availability_cache.get(model)
    if cached and (now - cached[2]) < 60:
        return cached[0], cached[1]
    ok, reason = provider.check_model_available(model, timeout_sec)
    _model_availability_cache[model] = (ok, reason, now)
    return ok, reason


_LANG_NAMES: dict[str, str] = {
    "de": "German",
    "ar": "Arabic",
    "ur": "Urdu",
    "fa": "Persian",
    "hi": "Hindi",
    "bn": "Bengali",
    "en": "English",
    "fr": "French",
}


def _build_cleanup_prompt(blocks: list[TextBlock], line_text: list[str], lang: str = "de") -> str:
    lang_name = _LANG_NAMES.get((lang or "").strip().lower(), "German")
    lines = []
    for idx, block in enumerate(blocks):
        source = line_text[idx] if idx < len(line_text) else block.text
        lines.append({
            "line_index": idx,
            "reading_order": block.reading_order,
            "bbox": block.bbox,
            "confidence": block.confidence,
            "text": source,
        })
    payload = json.dumps(lines, ensure_ascii=False)
    return (
        f"You are an OCR correction specialist for {lang_name} documents: bureaucracy letters, invoices, forms, and noisy scans.\n"
        "Correct ONLY OCR mistakes in the provided lines.\n"
        "Rules:\n"
        "1) Preserve line count exactly.\n"
        "2) Preserve table/form alignment and separators, including colon alignment and checkbox markers.\n"
        "3) Preserve line breaks exactly per line.\n"
        "4) Do not hallucinate new entities, dates, amounts, or addresses.\n"
        "5) Preserve the original script and writing direction; never transliterate or translate.\n"
        "6) If uncertain, keep the original text unchanged.\n"
        "Return strictly JSON: {\"lines\":[\"...\", ...]} with exactly the same number of lines as input.\n"
        f"Input lines: {payload}"
    )


def _chunk_low_confidence_blocks(blocks: list[TextBlock], max_chars: int) -> list[list[int]]:
    low_indexes = [idx for idx, block in enumerate(blocks) if block.confidence <= OCR_CORRECTION_BLOCK_CONFIDENCE_THRESHOLD and block.text.strip()]
    if not low_indexes:
        return []
    chunks: list[list[int]] = []
    current: list[int] = []
    current_chars = 0
    for idx in low_indexes:
        block_chars = len(blocks[idx].text)
        if current and current_chars+block_chars > max_chars:
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(idx)
        current_chars += block_chars
    if current:
        chunks.append(current)
    return chunks


def _safe_confidence_delta(before: float, after: float) -> float:
    delta = after - before
    if delta > 1:
        return 1.0
    if delta < -1:
        return -1.0
    return round(delta, 4)


def _record_correction_stats(stats: CorrectionStats) -> None:
    with _correction_state_lock:
        _correction_state.calls_total += 1
        if stats.applied:
            _correction_state.applied_total += 1
        if stats.reason and not stats.applied:
            _correction_state.failures_total += 1
        _correction_state.latency_ms_total += stats.latency_ms
        _correction_state.changed_characters_total += stats.changed_characters
        _correction_state.confidence_delta_total += stats.confidence_delta


def _dict_from_stats(stats: CorrectionStats) -> dict[str, Any]:
    return {
        "applied": stats.applied,
        "model": stats.model,
        "latency_ms": round(stats.latency_ms, 2),
        "changed_characters": stats.changed_characters,
        "confidence_delta": stats.confidence_delta,
        "corrected_blocks": stats.corrected_blocks,
        "considered_blocks": stats.considered_blocks,
        "retries": stats.retries,
        "rejected_lines": stats.rejected_lines,
        "reason": stats.reason,
    }


def _unified_diff(raw_text: str, corrected_text: str) -> str:
    if raw_text == corrected_text:
        return ""
    lines = list(difflib.unified_diff(
        raw_text.splitlines(),
        corrected_text.splitlines(),
        fromfile="raw_ocr",
        tofile="corrected_ocr",
        lineterm="",
    ))
    return "\n".join(lines)


def _should_apply_correction(*, lang: str, mode: str, enabled_override: bool | None) -> bool:
    if enabled_override is not None:
        return bool(enabled_override)
    if not OCR_CORRECTION_ENABLED:
        return False
    lang = (lang or "").strip().lower()
    if lang not in OCR_CORRECTION_LANGS:
        return False
    # Keep Fast mode snappy; correction is primarily for Studio/layout and OCR-only extraction.
    return mode in {"layout", "ocr_only"}


def _apply_llm_correction(
    *,
    image: Image.Image,
    blocks: list[TextBlock],
    lang: str,
    mode: str,
    enabled_override: bool | None,
    model_override: str | None,
) -> tuple[list[TextBlock], CorrectionStats, str]:
    stats = CorrectionStats(applied=False, model=(model_override or OCR_CORRECTION_MODEL).strip() or OCR_CORRECTION_MODEL)
    raw_text, _ = _summarise(blocks)

    if not blocks:
        stats.reason = "no_blocks"
        _record_correction_stats(stats)
        return blocks, stats, raw_text

    if not _should_apply_correction(lang=lang, mode=mode, enabled_override=enabled_override):
        stats.reason = "correction_not_enabled_for_request"
        _record_correction_stats(stats)
        return blocks, stats, raw_text

    provider = _get_correction_provider(enabled_override)
    if provider.name() == "noop":
        stats.reason = "correction_provider_unavailable"
        _record_correction_stats(stats)
        return blocks, stats, raw_text

    available, reason = _check_model_available_cached(provider, stats.model, OCR_CORRECTION_TIMEOUT)
    if not available:
        stats.reason = reason or "model_unavailable"
        _record_correction_stats(stats)
        return blocks, stats, raw_text

    chunk_indexes = _chunk_low_confidence_blocks(blocks, OCR_CORRECTION_CHUNK_CHARS)
    if not chunk_indexes:
        stats.reason = "no_low_confidence_blocks"
        _record_correction_stats(stats)
        return blocks, stats, raw_text

    corrected = [block.model_copy() for block in blocks]
    low_before = []
    low_after = []
    start = time.perf_counter()
    total_changed_chars = 0
    total_retries = 0

    for idx_group in chunk_indexes:
        sub_blocks = [corrected[idx] for idx in idx_group]
        sub_lines = [corrected[idx].text for idx in idx_group]
        prompt = _build_cleanup_prompt(sub_blocks, sub_lines, lang=lang)
        corrected_lines, retries, err = provider.correct_chunk(
            model=stats.model,
            prompt=prompt,
            image=image,
            timeout_sec=OCR_CORRECTION_TIMEOUT,
            max_retries=OCR_CORRECTION_MAX_RETRIES,
        )
        total_retries += retries
        if err is not None or corrected_lines is None:
            stats.reason = err or "correction_failed"
            continue
        if len(corrected_lines) != len(idx_group):
            stats.reason = "line_count_mismatch"
            continue

        for local_idx, global_idx in enumerate(idx_group):
            before = corrected[global_idx]
            before_text = before.text
            after_text = corrected_lines[local_idx]
            low_before.append(before.confidence)
            if after_text != before_text:
                # Hallucination guard: reject corrections that diverge too far
                # from the raw OCR line. Zero-shot LLM correction can degrade
                # CER (arXiv:2502.01205); a low character-level similarity is a
                # strong signal the model rewrote rather than corrected.
                similarity = difflib.SequenceMatcher(None, before_text, after_text).ratio()
                if similarity < OCR_CORRECTION_MIN_SIMILARITY:
                    stats.rejected_lines += 1
                    logger.info(
                        "ocr_correction_line_rejected",
                        extra={"lang": lang, "similarity": round(similarity, 4), "threshold": OCR_CORRECTION_MIN_SIMILARITY},
                    )
                    low_after.append(before.confidence)
                    continue
                total_changed_chars += abs(len(after_text) - len(before_text)) + sum(
                    1 for a, b in zip(before_text, after_text) if a != b
                )
                boosted = min(1.0, max(before.confidence, 0.90))
                corrected[global_idx] = before.model_copy(update={"text": after_text, "confidence": round(boosted, 4)})
                low_after.append(boosted)
            else:
                low_after.append(before.confidence)

    stats.latency_ms = (time.perf_counter() - start) * 1000.0
    stats.considered_blocks = sum(len(group) for group in chunk_indexes)
    stats.corrected_blocks = sum(1 for idx in range(len(blocks)) if corrected[idx].text != blocks[idx].text)
    stats.changed_characters = total_changed_chars
    stats.retries = total_retries
    if low_before and low_after:
        before_avg = sum(low_before) / len(low_before)
        after_avg = sum(low_after) / len(low_after)
        stats.confidence_delta = _safe_confidence_delta(before_avg, after_avg)
    stats.applied = stats.corrected_blocks > 0
    if stats.applied:
        stats.reason = "ok"
    elif stats.reason == "":
        stats.reason = "no_changes"

    _record_correction_stats(stats)
    return corrected, stats, raw_text


def _parse_lang(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "auto"
    return raw.strip()


def _parse_dpi(raw: object) -> int:
    if raw is None or raw == "":
        return 200
    try:
        dpi = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid dpi value")
    if dpi < 72:
        raise HTTPException(status_code=422, detail="dpi must be at least 72")
    if dpi > MAX_PDF_DPI:
        logger.warning("Requested dpi=%d exceeds MAX_PDF_DPI=%d; clamping", dpi, MAX_PDF_DPI)
        dpi = MAX_PDF_DPI
    return dpi


def _write_upload_to_temp_pdf(upload: UploadFile, max_bytes: int | None = None) -> str:
    if max_bytes is None:
        max_bytes = MAX_PDF_UPLOAD_BYTES
    suffix = os.path.splitext(upload.filename or "")[1].lower() or ".pdf"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        with tmp:
            bytes_written = 0
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"PDF file exceeds max size of {max_bytes} bytes"
                        ),
                    )
                tmp.write(chunk)
        return tmp.name
    except Exception:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
        raise


def _write_pdf_bytes_to_temp_pdf(pdf_bytes: bytes, max_bytes: int | None = None) -> str:
    if max_bytes is None:
        max_bytes = MAX_PDF_UPLOAD_BYTES
    if len(pdf_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"PDF file exceeds max size of {max_bytes} bytes",
        )

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    try:
        with tmp:
            tmp.write(pdf_bytes)
        return tmp.name
    except Exception:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
        raise


def _resolve_shared_pdf_path(raw_path: object) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(status_code=400, detail="file_path is required")
    if not OCR_SHARED_STORAGE_DIR:
        raise HTTPException(status_code=400, detail="shared file access is not enabled")

    resolved = os.path.realpath(raw_path.strip())
    try:
        if os.path.commonpath([resolved, OCR_SHARED_STORAGE_DIR]) != OCR_SHARED_STORAGE_DIR:
            raise HTTPException(status_code=400, detail="file_path must be inside shared storage dir")
    except ValueError:
        raise HTTPException(status_code=400, detail="file_path must be inside shared storage dir")

    if not os.path.exists(resolved):
        raise HTTPException(status_code=404, detail="shared PDF file does not exist")
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=400, detail="file_path must point to a file")

    try:
        size = os.path.getsize(resolved)
    except OSError as exc:
        logger.exception("Shared PDF stat error: %s", exc)
        raise HTTPException(status_code=422, detail="Cannot access shared PDF file")
    if size > MAX_PDF_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"PDF file exceeds max size of {MAX_PDF_UPLOAD_BYTES} bytes",
        )

    return resolved


def _ocr_pdf_file(
    file_path: str,
    lang: str,
    dpi: int,
    min_confidence: float | None = None,
    debug_output_dir: str | None = None,
    export_json_path: str | None = None,
    mode: str = "overlay",
    correction_enabled: bool | None = None,
    correction_model: str | None = None,
    visual_diff_mode: bool = False,
    max_pages: int | None = None,
    engine: str = "paddle",
) -> OCRPdfResponse:
    if max_pages is None:
        max_pages = MAX_PDF_PAGES

    try:
        from unlimited_ocr import resolve_engine

        resolved_engine = resolve_engine(engine, lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if resolved_engine == "unlimited":
        return _ocr_pdf_with_unlimited(
            file_path=file_path,
            lang=lang,
            dpi=dpi,
            min_confidence=min_confidence,
            debug_output_dir=debug_output_dir,
            export_json_path=export_json_path,
            mode=mode,
            correction_enabled=correction_enabled,
            correction_model=correction_model,
            visual_diff_mode=visual_diff_mode,
            max_pages=max_pages,
        )

    try:
        info = pdfinfo_from_path(file_path)
        page_count = int(info["Pages"])
    except Exception as exc:
        logger.exception("PDF metadata read error: %s", exc)
        raise HTTPException(
            status_code=422,
            detail="Cannot convert PDF to images — ensure it is a valid PDF file",
        )

    if page_count > max_pages:
        logger.warning(
            "Rejecting PDF with too many pages: pages=%d max=%d file=%s",
            page_count,
            max_pages,
            file_path,
        )
        raise HTTPException(
            status_code=413,
            detail=f"PDF exceeds max page count of {max_pages}",
        )

    pages: list[PageResult] = []
    raw_pages: list[str] = []
    correction_stats: list[CorrectionStats] = []
    full_text_buffer = io.StringIO()
    raw_text_buffer = io.StringIO()
    wrote_text = False
    wrote_raw_text = False
    confidence_sum = 0.0
    confidence_count = 0

    for page_num in range(1, page_count + 1):
        debug_image_path = None
        t_render_start = time.perf_counter()
        try:
            with tempfile.TemporaryDirectory(prefix="loklingo-ocr-render-") as render_dir:
                images = convert_from_path(
                    file_path,
                    dpi=dpi,
                    first_page=page_num,
                    last_page=page_num,
                    output_folder=render_dir,
                    paths_only=True,
                    thread_count=1,
                )
                if not images:
                    raise ValueError(f"no image returned for page {page_num}")
                image_path = images[0]

                with Image.open(image_path) as image:
                    render_ms = (time.perf_counter() - t_render_start) * 1000
                    t_ocr_start = time.perf_counter()
                    try:
                        blocks = _ocr_pil_image(image, lang, source_dpi=dpi, min_confidence=min_confidence)
                    except Exception as exc:
                        logger.exception("OCR engine error on page %d: %s", page_num, exc)
                        blocks = []
                    ocr_ms = (time.perf_counter() - t_ocr_start) * 1000

                    corrected_blocks, page_correction, raw_page_text = _apply_llm_correction(
                        image=image,
                        blocks=blocks,
                        lang=lang,
                        mode=mode,
                        enabled_override=correction_enabled,
                        model_override=correction_model,
                    )
                    blocks = corrected_blocks
                    correction_stats.append(page_correction)

                    if debug_output_dir:
                        base_name = os.path.splitext(os.path.basename(file_path))[0] or "page"
                        debug_image_path = os.path.join(debug_output_dir, f"{base_name}-page-{page_num:04d}.png")
                        try:
                            _write_debug_overlay(image, blocks, debug_image_path)
                        except Exception as exc:
                            logger.warning("Failed to write OCR debug overlay for page %d: %s", page_num, exc)
                            debug_image_path = None
        except Exception as exc:
            logger.exception("PDF→image conversion error on page %d: %s", page_num, exc)
            raise HTTPException(
                status_code=422,
                detail="Cannot convert PDF to images — ensure it is a valid PDF file",
            )

        logger.info(
            "page %d/%d render_ms=%.0f ocr_ms=%.0f blocks=%d",
            page_num, page_count, render_ms, ocr_ms, len(blocks),
        )

        page_text, page_conf = _summarise(blocks)
        raw_pages.append(raw_page_text)
        pages.append(
            PageResult(
                page_number=page_num,
                text=page_text,
                confidence=page_conf,
                blocks=blocks,
                debug_image_path=debug_image_path,
                raw_text=raw_page_text if visual_diff_mode else None,
                correction_diff=_unified_diff(raw_page_text, page_text) if visual_diff_mode else None,
                correction=_dict_from_stats(correction_stats[-1]) if correction_stats else None,
            )
        )

        if raw_page_text:
            if wrote_raw_text:
                raw_text_buffer.write("\n")
            raw_text_buffer.write(raw_page_text)
            wrote_raw_text = True
        if page_text:
            if wrote_text:
                full_text_buffer.write("\n")
            full_text_buffer.write(page_text)
            wrote_text = True
        confidence_sum += sum(block.confidence for block in blocks)
        confidence_count += len(blocks)

    full_text = full_text_buffer.getvalue()
    raw_full_text = raw_text_buffer.getvalue()
    full_text_buffer.close()
    raw_text_buffer.close()
    avg_conf = round(confidence_sum / confidence_count, 4) if confidence_count else 0.0
    response = OCRPdfResponse(text=full_text, confidence=avg_conf, pages=pages)
    if visual_diff_mode:
        response.raw_text = raw_full_text
        response.correction_diff = _unified_diff(raw_full_text, full_text)
    if correction_stats:
        aggregate = CorrectionStats(
            applied=any(stat.applied for stat in correction_stats),
            model=next((stat.model for stat in correction_stats if stat.model), correction_model or OCR_CORRECTION_MODEL),
            latency_ms=sum(stat.latency_ms for stat in correction_stats),
            changed_characters=sum(stat.changed_characters for stat in correction_stats),
            confidence_delta=round(sum(stat.confidence_delta for stat in correction_stats), 4),
            corrected_blocks=sum(stat.corrected_blocks for stat in correction_stats),
            considered_blocks=sum(stat.considered_blocks for stat in correction_stats),
            retries=sum(stat.retries for stat in correction_stats),
            reason="ok" if any(stat.applied for stat in correction_stats) else "no_changes",
        )
        response.correction = _dict_from_stats(aggregate)
    response.exported_json_path = _write_json_export(response, export_json_path)
    return response


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _gpu_available() -> bool:
    """Return True if a CUDA-capable GPU is visible to the process."""
    try:
        import paddle  # type: ignore
        return bool(paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0)
    except Exception:
        return False


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=unlimited_ocr.metrics_text(), media_type="text/plain; version=0.0.4")


@app.get("/health")
def health() -> dict:
    with _cache_lock:
        warmed_models = list(_ocr_cache.keys())

    return {
        "status": "ok",
        "service": "loklingo-ocr",
        "version": "2.2.0",
        "gpu_available": _gpu_available(),
        "models_warmed": warmed_models,
        "models_warmed_count": len(warmed_models),
        "ocr_correction_enabled": OCR_CORRECTION_ENABLED,
        "ocr_correction_model": OCR_CORRECTION_MODEL,
        "ocr_vlm_fallback_enabled": OCR_VLM_FALLBACK_ENABLED,
        "ocr_vlm_model": OCR_VLM_MODEL,
        "ocr_vlm_langs": sorted(OCR_VLM_LANGS),
        "ocr_surya_enabled": OCR_SURYA_ENABLED,
        "ocr_surya_langs": sorted(OCR_SURYA_LANGS),
        "ocr_ensemble_enabled": OCR_ENSEMBLE_ENABLED,
        "ollama_base_url": OLLAMA_BASE_URL,
        "ollama_local_only": _is_local_ollama_url(OLLAMA_BASE_URL),
        "ocr_unlimited_enabled": OCR_UNLIMITED_ENABLED,
        "ocr_unlimited_model": OCR_UNLIMITED_MODEL,
        "ocr_unlimited_backend": OCR_UNLIMITED_BACKEND,
        "ocr_unlimited_base_url": OCR_UNLIMITED_BASE_URL,
        "ocr_unlimited_ready": unlimited_ocr.check_sidecar_health(),
        "ocr_correction_metrics": {
            "calls_total": _correction_state.calls_total,
            "applied_total": _correction_state.applied_total,
            "failures_total": _correction_state.failures_total,
            "latency_ms_total": round(_correction_state.latency_ms_total, 2),
            "changed_characters_total": _correction_state.changed_characters_total,
            "confidence_delta_total": round(_correction_state.confidence_delta_total, 4),
        },
    }


@app.post("/api/v1/ocr", response_model=OCRImageResponse)
@app.post("/ocr/image", response_model=OCRImageResponse)
def ocr_image(req: OCRImageRequest) -> OCRImageResponse:
    """Extract text and bounding boxes from a single image."""
    try:
        image_bytes = base64.b64decode(req.image_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 image data")

    try:
        image = Image.open(io.BytesIO(image_bytes))
    except Exception:
        raise HTTPException(status_code=422, detail="Cannot decode image — unsupported format")

    blocks: list[TextBlock] = []
    raw_text: str | None = None
    correction_stats = CorrectionStats()

    try:
        resolved_engine = unlimited_ocr.resolve_engine(req.engine, req.lang)
    except ValueError as exc:
        image.close()
        raise HTTPException(status_code=400, detail=str(exc))

    if resolved_engine == "unlimited" and not unlimited_ocr.OCR_UNLIMITED_ENABLED:
        image.close()
        raise HTTPException(status_code=503, detail="Unlimited OCR is disabled")
    if resolved_engine == "unlimited":
        try:
            unlimited_blocks, _text, _quality = unlimited_ocr.request_unlimited_image(image)
            if not unlimited_blocks and unlimited_ocr.OCR_UNLIMITED_FALLBACK_TO_PADDLE:
                logger.warning("Unlimited image OCR returned no blocks; falling back to PaddleOCR")
                blocks = _ocr_pil_image(
                    image,
                    req.lang,
                    source_dpi=_extract_image_dpi(image),
                    min_confidence=req.min_confidence,
                )
                resolved_engine = "paddle"
            elif not unlimited_blocks:
                raise RuntimeError("Unlimited OCR returned no blocks")
            else:
                blocks = []
                # Coerce adapter dicts into the service's existing Pydantic model.
                for block in unlimited_blocks:
                    blocks.append(
                        TextBlock(
                            text=block.get("text", ""),
                            confidence=float(block.get("confidence", 0.0)),
                            reading_order=int(block.get("reading_order", 0)),
                            bbox=list(block.get("bbox", [0.0, 0.0, float(image.width), float(image.height)])),
                            region_class=str(block.get("region_class", "body")),
                            hierarchy_level=int(block.get("hierarchy_level", 0)),
                            column_id=int(block.get("column_id", 0)),
                        )
                    )
                resolved_engine = "unlimited"
        except Exception as exc:
            if unlimited_ocr.OCR_UNLIMITED_FALLBACK_TO_PADDLE:
                unlimited_ocr.record_fallback()
                logger.warning("Unlimited image OCR failed; falling back to PaddleOCR: %s", exc)
                blocks = _ocr_pil_image(
                    image,
                    req.lang,
                    source_dpi=_extract_image_dpi(image),
                    min_confidence=req.min_confidence,
                )
                resolved_engine = "paddle"
            else:
                image.close()
                raise HTTPException(status_code=502, detail=str(exc))
    else:
        try:
            blocks = _ocr_pil_image(
                image,
                req.lang,
                source_dpi=_extract_image_dpi(image),
                min_confidence=req.min_confidence,
            )
            corrected_blocks, correction_stats, raw_text = _apply_llm_correction(
                image=image,
                blocks=blocks,
                lang=req.lang,
                mode=req.mode,
                enabled_override=req.ocr_correction_enabled,
                model_override=req.ocr_correction_model,
            )
            blocks = corrected_blocks
        except Exception as exc:
            logger.exception("OCR engine error on image: %s", exc)
            try:
                image.close()
            except Exception:
                pass
            raise HTTPException(status_code=500, detail="OCR processing failed")
        finally:
            try:
                image.close()
            except Exception:
                pass
    try:
        image.close()
    except Exception:
        pass

    text, confidence = _summarise(blocks)
    debug_image_path = None
    if req.debug_output_dir:
        debug_image_path = os.path.join(req.debug_output_dir, "ocr-image-debug.png")
        try:
            rendered = Image.open(io.BytesIO(image_bytes))
            try:
                _write_debug_overlay(rendered, blocks, debug_image_path)
            finally:
                rendered.close()
        except Exception as exc:
            logger.warning("Failed to write OCR debug overlay: %s", exc)
            debug_image_path = None

    response = OCRImageResponse(text=text, confidence=confidence, blocks=blocks, debug_image_path=debug_image_path)
    if resolved_engine in {"paddle", "unlimited"}:
        response.engine = resolved_engine
        if resolved_engine == "unlimited":
            response.engine_version = OCR_UNLIMITED_MODEL
    if req.visual_diff_mode and raw_text is not None:
        response.raw_text = raw_text
        response.correction_diff = _unified_diff(raw_text, text)
    response.correction = _dict_from_stats(correction_stats)
    response.exported_json_path = _write_json_export(response, req.export_json_path)
    return response


@app.post("/api/v1/ocr/pdf", response_model=OCRPdfResponse)
@app.post("/ocr/pdf", response_model=OCRPdfResponse)
async def ocr_pdf(request: Request) -> OCRPdfResponse:
    """Extract text and bounding boxes from an uploaded PDF or shared file path."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            payload = OCRPdfRequest.model_validate(await request.json())
        except Exception as exc:
            logger.exception("Invalid OCR JSON request: %s", exc)
            raise HTTPException(status_code=400, detail="Invalid JSON request body")

        lang = _parse_lang(payload.lang)
        dpi = _parse_dpi(payload.dpi)
        min_confidence = payload.min_confidence

        if payload.file_path:
            file_path = _resolve_shared_pdf_path(payload.file_path)
            return _ocr_pdf_file(
                file_path,
                lang,
                dpi,
                min_confidence=min_confidence,
                debug_output_dir=payload.debug_output_dir,
                export_json_path=payload.export_json_path,
                mode=payload.mode,
                correction_enabled=payload.ocr_correction_enabled,
                correction_model=payload.ocr_correction_model,
                visual_diff_mode=payload.visual_diff_mode,
                engine=payload.engine,
            )

        if payload.pdf_b64:
            try:
                pdf_bytes = base64.b64decode(payload.pdf_b64)
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid base64 PDF data")

            file_path = ""
            try:
                file_path = _write_pdf_bytes_to_temp_pdf(pdf_bytes)
                return _ocr_pdf_file(
                    file_path,
                    lang,
                    dpi,
                    min_confidence=min_confidence,
                    debug_output_dir=payload.debug_output_dir,
                    export_json_path=payload.export_json_path,
                    mode=payload.mode,
                    correction_enabled=payload.ocr_correction_enabled,
                    correction_model=payload.ocr_correction_model,
                    visual_diff_mode=payload.visual_diff_mode,
                )
            finally:
                if file_path:
                    try:
                        os.remove(file_path)
                    except OSError:
                        logger.warning("Failed to remove temp PDF: %s", file_path)

        raise HTTPException(status_code=400, detail="file_path or pdf_b64 is required")

    if not content_type.startswith("multipart/form-data"):
        raise HTTPException(
            status_code=415,
            detail="Content-Type must be multipart/form-data or application/json",
        )

    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, (UploadFile, StarletteUploadFile)):
        raise HTTPException(status_code=400, detail="file is required (multipart field: file)")

    lang = _parse_lang(form.get("lang"))
    dpi = _parse_dpi(form.get("dpi"))
    try:
        min_confidence = float(form.get("min_confidence") or OCR_MIN_CONFIDENCE)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid min_confidence value")
    debug_output_dir = form.get("debug_output_dir") or None
    export_json_path = form.get("export_json_path") or None
    mode = str(form.get("mode") or "overlay")
    visual_diff_mode = str(form.get("visual_diff_mode") or "").strip().lower() in {"1", "true", "yes", "on"}
    correction_enabled_form = form.get("ocr_correction_enabled")
    correction_enabled = None
    if correction_enabled_form is not None:
        correction_enabled = str(correction_enabled_form).strip().lower() in {"1", "true", "yes", "on"}
    correction_model = str(form.get("ocr_correction_model") or "").strip() or None

    file_path = ""
    try:
        file_path = _write_upload_to_temp_pdf(upload)
        return _ocr_pdf_file(
            file_path,
            lang,
            dpi,
            min_confidence=min_confidence,
            debug_output_dir=debug_output_dir,
            export_json_path=export_json_path,
            mode=mode,
            correction_enabled=correction_enabled,
            correction_model=correction_model,
            visual_diff_mode=visual_diff_mode,
            engine=str(form.get("engine") or "paddle"),
        )
    finally:
        await upload.close()
        if file_path:
            try:
                os.remove(file_path)
            except OSError:
                logger.warning("Failed to remove temp PDF: %s", file_path)



def _request_unlimited_window(
    page_images: list[Image.Image],
    page_numbers: list[int],
) -> list[tuple[int, str]]:
    """Request a page window, splitting on page-count mismatch.

    The v1 model can merge or omit pages in sparse/similar multi-page windows. Retrying
    with halves preserves content and eventually degrades to one page per request instead
    of failing the entire PDF.
    """
    if not page_images:
        return []
    max_tokens = OCR_UNLIMITED_MAX_OUTPUT_TOKENS_PER_PAGE * len(page_images)
    pages = unlimited_ocr.request_unlimited_pdf(
        page_images,
        page_numbers,
        max_tokens=max_tokens,
        strict=False,
    )
    if len(pages) == len(page_images):
        # Retry individual pages whose output collapsed into repeated lines.
        images_by_page = dict(zip(page_numbers, page_images))
        adjusted: list[tuple[int, str]] = []
        for page_number, text in pages:
            if len(page_images) > 1 and unlimited_ocr.is_degenerate_page(text):
                single = unlimited_ocr.request_unlimited_pdf(
                    [images_by_page[page_number]],
                    [page_number],
                    max_tokens=OCR_UNLIMITED_RETRY_OUTPUT_TOKENS,
                    strict=False,
                )
                if single and unlimited_ocr.is_degenerate_page(single[0][1]) is False:
                    logger.warning("unlimited_page_degeneration_retry page=%d", page_number)
                    text = single[0][1]
            adjusted.append((page_number, text))
        return adjusted
    if len(page_images) == 1:
        if pages:
            return pages[:1]
        return [(page_numbers[0], "")]
    midpoint = len(page_images) // 2
    logger.warning(
        "unlimited_page_window_split inputs=%d outputs=%d left=%d right=%d",
        len(page_images),
        len(pages),
        midpoint,
        len(page_images) - midpoint,
    )
    return _request_unlimited_window(page_images[:midpoint], page_numbers[:midpoint]) +         _request_unlimited_window(page_images[midpoint:], page_numbers[midpoint:])


def _ocr_pdf_with_unlimited(
    file_path: str,
    lang: str,
    dpi: int,
    min_confidence: float | None = None,
    debug_output_dir: str | None = None,
    export_json_path: str | None = None,
    mode: str = "overlay",
    correction_enabled: bool | None = None,
    correction_model: str | None = None,
    visual_diff_mode: bool = False,
    max_pages: int | None = None,
) -> OCRPdfResponse:
    if max_pages is None:
        max_pages = MAX_PDF_PAGES
    try:
        info = pdfinfo_from_path(file_path)
        page_count = int(info["Pages"])
    except Exception as exc:
        logger.exception("PDF metadata read error: %s", exc)
        raise HTTPException(
            status_code=422,
            detail="Cannot convert PDF to images — ensure it is a valid PDF file",
        )

    if page_count > max_pages:
        raise HTTPException(
            status_code=413,
            detail=f"PDF exceeds max page count of {max_pages}",
        )

    dpi = min(max(dpi, 72), MAX_PDF_DPI)
    window_size = min(max(OCR_UNLIMITED_MAX_PAGES_PER_REQUEST, 1), 100)
    overlap = max(min(OCR_UNLIMITED_PAGE_OVERLAP, window_size - 1), 0)

    # Build page windows with absolute page indices. Overlap windows help preserve
    # cross-page context, but duplicate outputs are discarded during merge.
    windows = unlimited_ocr.plan_page_windows(page_count, window_size, overlap)

    page_results: list[PageResult | None] = [None for _ in range(page_count)]
    page_warnings: list[str] = []
    full_text_buffer = io.StringIO()
    raw_text_buffer = io.StringIO()
    confidence_count = 0
    truncated_pages = 0

    for window_start, window_end in windows:
        paths: list[str] = []
        page_numbers = list(range(window_start + 1, window_end + 1))
        try:
            with tempfile.TemporaryDirectory(prefix="loklingo-uocr-render-") as render_dir:
                converted = convert_from_path(
                    file_path,
                    dpi=dpi,
                    first_page=window_start + 1,
                    last_page=window_end,
                    output_folder=render_dir,
                    paths_only=True,
                    thread_count=1,
                )
                if not converted:
                    raise ValueError("no image returned for Unlimited OCR page window")
                paths = list(converted)
                images: list[Image.Image] = []
                for path in paths:
                    with Image.open(path) as image:
                        image.load()
                        images.append(image.copy())
                if len(images) != len(page_numbers):
                    raise RuntimeError(
                        f"rendered {len(images)} images for {len(page_numbers)} pages"
                    )

                window_pages = _request_unlimited_window(images, page_numbers)

                for image, absolute_page, raw_page_text in zip(images, page_numbers, [p[1] for p in window_pages]):
                    if page_results[absolute_page - 1] is not None:
                        # Overlap output has already been merged for this page.
                        continue
                    blocks, plain_text, parse_warnings, quality = unlimited_ocr.parse_unlimited_markdown(
                        raw_page_text,
                        image.width,
                        image.height,
                        engine_version=OCR_UNLIMITED_MODEL,
                    )
                    raw_page_text_stripped = raw_page_text.strip()
                    page_warnings.extend(
                        f"page {absolute_page}: {warning}" for warning in parse_warnings
                    )
                    if quality.get("repetition_ratio", 0.0) > 0.05:
                        page_warnings.append(f"page {absolute_page}: possible repeated output detected")
                    unlimited_ocr.record_page_quality(quality)
                    if quality.get("degenerate"):
                        page_warnings.append(f"page {absolute_page}: degenerate output detected")
                    if quality.get("markup_leak"):
                        page_warnings.append(f"page {absolute_page}: unparsed grounding markers")

                    text_blocks = []
                    for block in blocks:
                        text_blocks.append(
                            TextBlock(
                                text=block.get("text", ""),
                                confidence=float(block.get("confidence", 0.0)),
                                reading_order=int(block.get("reading_order", 0)),
                                bbox=list(block.get("bbox", [])),
                                region_class=str(block.get("region_class", "body")),
                                hierarchy_level=int(block.get("hierarchy_level", 0)),
                                column_id=int(block.get("column_id", 0)),
                            )
                        )

                    page_result = PageResult(
                        page_number=absolute_page,
                        text=plain_text,
                        confidence=0.0,
                        blocks=text_blocks,
                        raw_text=raw_page_text_stripped if visual_diff_mode else None,
                        correction=None,
                        engine="unlimited",
                        quality=quality,
                    )
                    page_results[absolute_page - 1] = page_result

                    if plain_text:
                        if full_text_buffer.tell():
                            full_text_buffer.write("\n")
                        full_text_buffer.write(plain_text)
                    if visual_diff_mode and raw_page_text_stripped:
                        if raw_text_buffer.tell():
                            raw_text_buffer.write("\n")
                        raw_text_buffer.write(raw_page_text_stripped)
        except Exception as exc:
            logger.exception("Unlimited PDF OCR failed on pages %d-%d: %s", window_start + 1, window_end, exc)
            if OCR_UNLIMITED_FALLBACK_TO_PADDLE:
                logger.warning("Falling back to PaddleOCR for PDF %s", file_path)
                result = _ocr_pdf_file(
                    file_path,
                    lang,
                    dpi,
                    min_confidence=min_confidence,
                    debug_output_dir=debug_output_dir,
                    export_json_path=export_json_path,
                    mode=mode,
                    correction_enabled=correction_enabled,
                    correction_model=correction_model,
                    visual_diff_mode=visual_diff_mode,
                    max_pages=max_pages,
                    engine="paddle",
                )
                result.engine = "paddle"
                result.fallback_from = "unlimited"
                if result.warnings:
                    result.warnings = ["fell back from unlimited OCR to PaddleOCR"] + result.warnings
                else:
                    result.warnings = ["fell back from unlimited OCR to PaddleOCR"]
                return result
            raise HTTPException(status_code=502, detail=f"Unlimited PDF OCR failed: {exc}")

    if any(result is None for result in page_results):
        failed_pages = [index + 1 for index, result in enumerate(page_results) if result is None]
        if OCR_UNLIMITED_FALLBACK_TO_PADDLE:
            unlimited_ocr.record_fallback()
            result = _ocr_pdf_file(
                file_path,
                lang,
                dpi,
                min_confidence=min_confidence,
                debug_output_dir=debug_output_dir,
                export_json_path=export_json_path,
                mode=mode,
                correction_enabled=correction_enabled,
                correction_model=correction_model,
                visual_diff_mode=visual_diff_mode,
                max_pages=max_pages,
                engine="paddle",
            )
            result.engine = "paddle"
            result.fallback_from = "unlimited"
            result.warnings = (result.warnings or []) + [
                f"Unlimited OCR did not return pages: {failed_pages}"
            ]
            return result
        raise HTTPException(status_code=502, detail=f"Unlimited OCR did not return pages: {failed_pages}")

    pages = [result for result in page_results if result is not None]
    full_text = full_text_buffer.getvalue()
    full_raw = raw_text_buffer.getvalue() if visual_diff_mode else None
    response = OCRPdfResponse(
        text=full_text,
        confidence=0.0,
        pages=pages,
        exported_json_path=None,
        raw_text=full_raw,
        correction=None,
        engine="unlimited",
        engine_version=OCR_UNLIMITED_MODEL,
        warnings=page_warnings or None,
    )
    response.exported_json_path = _write_json_export(response, export_json_path)
    return response
