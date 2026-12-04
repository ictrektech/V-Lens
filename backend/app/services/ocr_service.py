"""OCR processing service for invoice images using PaddleOCR."""

import base64
import logging
import re
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx
import numpy as np
from PIL import Image

from app.config import get_settings
from app.services.ocr_endpoint import get_or_create_endpoint_key
from app.services.ocr_local import (
    BUNDLED_SCHEDULER_MODEL,
    local_model_meta,
    registration_models,
)
from app.services.ocr_model_provision import model_repository, snapshot
from app.services.vos_token import get_vos_token, read_context_token
from invoice_core.extract import FieldExtractor, get_field_extractor
from invoice_core.parsers.pdf_text import extract_pdf_text_layer, render_pdf_pages

logger = logging.getLogger(__name__)

_OCR_SERVICE_TIMEOUT_SECONDS = 120.0
_LOW_CONFIDENCE = 60.0


@dataclass(frozen=True)
class PageOcr:
    """OCR output for one page, enough to gate and merge without re-parsing."""

    index: int
    text: str
    confidence: float
    lines: List[Dict[str, Any]]
    low_conf_ratio: float
    line_count: int
    has_boxes: bool
    y_disorder: float
    source: str = "ocr"  # ocr | text_layer
    scored_lines: int = 0


# The upstream record this app owns in V-Scheduler. Stable across profiles so a
# restart refreshes the record it created instead of adopting a foreign one.
_OCR_UPSTREAM_NAME = "v-lens-ocr"


def effective_ocr_model(settings) -> str:
    """Catalog model OCR requests use: the selected worker or the built-in one."""
    return (
        getattr(settings, "v_scheduler_ocr_override_model", "")
        or settings.v_scheduler_ocr_model
        or ""
    ).strip()

# Thread lock for singleton initialization
_ocr_lock = threading.Lock()


class OCRService:
    """Handles OCR processing for invoice images using PaddleOCR."""

    def __init__(self):
        self._ocr = None
        self._init_lock = threading.Lock()

    @property
    def ocr(self):
        """Lazy-load PaddleOCR instance (thread-safe)."""
        if self._ocr is None:
            with self._init_lock:
                # Double-check after acquiring lock
                if self._ocr is None:
                    from paddleocr import PaddleOCR
                    import logging as log_module
                    # Suppress PaddleOCR logging
                    log_module.getLogger('ppocr').setLevel(log_module.WARNING)
                    log_module.getLogger('paddlex').setLevel(log_module.WARNING)
                    logger.info("Initializing PaddleOCR...")
                    self._ocr = PaddleOCR(
                        use_angle_cls=True,
                        lang='ch',
                    )
                    logger.info("PaddleOCR initialized successfully")
        return self._ocr

    def _extract_text_from_result(self, result) -> Tuple[List[str], List[float], List[Dict[str, Any]]]:
        """Extract text, confidences, and line metadata from OCR result (v2.x API)."""
        text_lines: List[str] = []
        confidences: List[float] = []
        line_items: List[Dict[str, Any]] = []

        if not result:
            return text_lines, confidences, line_items

        # PaddleOCR v2.x returns list of [bbox, (text, confidence)]
        for item in result:
            if isinstance(item, list) and len(item) >= 2:
                bbox = item[0]
                if isinstance(item[1], tuple) and len(item[1]) >= 2:
                    text, confidence = item[1]
                    if not text:
                        continue

                    conf_score = (
                        None
                        if confidence is None
                        else confidence * 100 if confidence <= 1.0 else confidence
                    )
                    text_lines.append(text)
                    if conf_score is not None:
                        confidences.append(conf_score)

                    if isinstance(bbox, list) and len(bbox) >= 4:
                        xs = [point[0] for point in bbox if isinstance(point, (list, tuple)) and len(point) >= 2]
                        ys = [point[1] for point in bbox if isinstance(point, (list, tuple)) and len(point) >= 2]
                        if xs and ys:
                            min_x = min(xs)
                            max_x = max(xs)
                            min_y = min(ys)
                            max_y = max(ys)
                            line_items.append({
                                "text": text,
                                "confidence": conf_score,
                                "bbox": bbox,
                                "min_x": min_x,
                                "max_x": max_x,
                                "min_y": min_y,
                                "max_y": max_y,
                                "center_x": (min_x + max_x) / 2,
                                "center_y": (min_y + max_y) / 2,
                            })

        return text_lines, confidences, line_items

    def _sort_lines_by_position(self, lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Sort OCR lines by approximate reading order (top-to-bottom, left-to-right)."""
        if not lines:
            return []
        return sorted(lines, key=lambda item: (round(item["min_y"] / 10), item["min_x"]))

    def _request_remote_ocr(self, base_url: str, image: Image.Image):
        """Call a compatible OCR service and return PaddleOCR-shaped lines."""
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        with httpx.Client(timeout=_OCR_SERVICE_TIMEOUT_SECONDS) as client:
            response = client.post(
                f"{base_url}/ocr",
                files={"file": ("invoice.png", buffer.getvalue(), "image/png")},
            )
            response.raise_for_status()
            payload = response.json()

        return [
            [
                line.get("bbox"),
                (line.get("text"), float(line.get("score") or 0.0)),
            ]
            for line in (payload.get("lines") or [])
            if isinstance(line, dict)
        ]

    def _request_local_ollama(self, settings, meta, image: Image.Image) -> list:
        """Call the local ollama runtime directly with the model's own prompt.

        The V-Scheduler OCR gateway wraps every model in a generic instruction
        prompt; OCR models such as DeepSeek-OCR echo that instruction in their
        output.  The local runtime is app-owned, so the catalog prompt is used
        verbatim and the response is treated as plain text.
        """
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        payload = {
            "model": meta.local_model_id,
            "stream": False,
            "options": {"num_ctx": 4096},
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": meta.prompt or "OCR:"},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{encoded}"},
                        },
                    ],
                }
            ],
        }
        with httpx.Client(timeout=_OCR_SERVICE_TIMEOUT_SECONDS) as client:
            response = client.post(
                f"{settings.ocr_ollama_api_url.rstrip('/')}/v1/chat/completions",
                json=payload,
            )
            response.raise_for_status()
            payload = response.json()
        choices = payload.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            content = (choices[0].get("message") or {}).get("content") or ""
        return self._plain_text_lines(content)

    @staticmethod
    def _plain_text_lines(content: str) -> list:
        """Convert a vision model's text into OCR lines without special tokens.

        DeepSeek-OCR emits grounding markers such as ``<|data_start|>`` and
        headings such as ``## <DOCUMENT>``; they are structural noise for the
        invoice parser and must not reach the stored raw text.
        """
        lines = []
        for raw in content.splitlines():
            line = re.sub(r"<\|[^|]*\|>", "", raw).strip()
            line = line.lstrip("#").strip()
            if not line or re.fullmatch(r"<[^<>]+>", line):
                continue
            lines.append([None, (line, None)])
        return lines

    def _recognize_in_process(self, image: Image.Image):
        result = self.ocr.ocr(np.array(image), cls=True)
        if result and result[0]:
            result = result[0]
        return result

    def _recognize(self, image: Image.Image, ocr_model: str | None = None):
        """Route one image through the configured OCR backend."""
        settings = get_settings()
        if ocr_model == BUNDLED_SCHEDULER_MODEL:
            # Explicit fallback selection: never touch the gateway.
            return self._recognize_in_process(image)
        base_url = settings.ocr_service_url.strip().rstrip("/")
        if base_url:
            logger.info("Using remote OCR service: %s", base_url)
            return self._request_remote_ocr(base_url, image)

        if settings.ocr_uses_v_scheduler():
            local_meta = local_model_meta(settings, ocr_model or effective_ocr_model(settings))
            if local_meta is not None:
                try:
                    logger.info("Using local ollama OCR model: %s", local_meta.local_model_id)
                    return self._request_local_ollama(settings, local_meta, image)
                except Exception as exc:  # noqa: BLE001 - gateway is the fallback
                    logger.warning(
                        "Local ollama OCR %s failed (%s); retrying through V-Scheduler",
                        local_meta.local_model_id,
                        exc,
                    )
            try:
                logger.info(
                    "Using V-Scheduler OCR gateway: %s", settings.v_scheduler_ocr_model
                )
                return self._request_v_scheduler_ocr(image, settings, ocr_model)
            except Exception as e:
                if ocr_model or getattr(settings, "v_lens_ocr_deployment_id", ""):
                    raise
                # Devices without a usable V-Scheduler OCR model must still
                # process invoices: fall back to the in-process backend.
                logger.warning(
                    "V-Scheduler OCR unavailable (%s); falling back to "
                    "in-process PaddleOCR",
                    e,
                )

        return self._recognize_in_process(image)

    def _request_v_scheduler_ocr(
        self, image: Image.Image, settings, ocr_model: str | None = None
    ) -> list:
        """Call the V-Scheduler unified OCR API (POST /v1/ocr).

        The caller's VOS access token is forwarded as the bearer credential,
        mirroring the v_scheduler LLM provider. V-Scheduler answers public
        models for any caller and private ones per the caller's permissions.

        ``ocr_model`` lets a caller pin this request to one OCR node (the
        per-invoice node selection); without it the admin-configured default
        model routes the call.
        """
        base_url = settings.v_scheduler_base_url.strip().rstrip("/")
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        token = get_vos_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with httpx.Client(timeout=_OCR_SERVICE_TIMEOUT_SECONDS) as client:
            response = client.post(
                f"{base_url}/ocr",
                headers=headers,
                data={"model": ocr_model or effective_ocr_model(settings)},
                files={"image": ("invoice.png", buffer.getvalue(), "image/png")},
            )
            response.raise_for_status()
            payload = response.json()

        return self._v_scheduler_blocks_to_lines(payload, image.size)

    def _v_scheduler_blocks_to_lines(
        self, payload: Dict[str, Any], size: Tuple[int, int]
    ) -> list:
        """Convert an ``ocr.result`` payload into PaddleOCR-shaped lines.

        The invoice pipeline maps fields onto pixel-space line boxes, so
        normalized polygons are scaled by the source image size here. Blocks
        without a polygon (vision-language backends) keep their text but no
        line box.
        """
        width, height = size
        normalized = payload.get("coordinate_space") == "normalized"
        lines = []
        for block in payload.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if not text:
                continue
            confidence = block.get("confidence")
            score = (
                float(confidence) if isinstance(confidence, (int, float)) else None
            )
            points = []
            for point in block.get("polygon") or []:
                if (
                    not isinstance(point, (list, tuple))
                    or len(point) < 2
                    or not all(isinstance(v, (int, float)) for v in point[:2])
                ):
                    continue
                x, y = point[0], point[1]
                points.append(
                    [x * width if normalized else x, y * height if normalized else y]
                )
            bbox = points if len(points) >= 3 else None
            lines.append([bbox, (text, score)])
        return lines

    def _page_from_result(self, index: int, result, source: str = "ocr") -> PageOcr:
        text_lines, confidences, line_items = self._extract_text_from_result(result)
        centers = [
            (line["min_y"] + line["max_y"]) / 2
            for line in line_items
            if line.get("min_y") is not None
        ]
        disorder = 0.0
        if len(centers) >= 3:
            drops = sum(1 for before, after in zip(centers, centers[1:]) if after - before > 10)
            disorder = drops / (len(centers) - 1)
        lines = self._sort_lines_by_position(line_items)
        text = "\n".join([line["text"] for line in lines] or text_lines)
        confidence = sum(confidences) / len(confidences) if confidences else 0.0
        low_ratio = (
            sum(1 for score in confidences if score < _LOW_CONFIDENCE) / len(confidences)
            if confidences
            else 0.0
        )
        return PageOcr(
            index=index,
            text=text,
            confidence=confidence,
            lines=lines,
            low_conf_ratio=low_ratio,
            line_count=len(lines),
            has_boxes=bool(line_items and line_items[0].get("bbox")),
            y_disorder=disorder,
            source=source,
            scored_lines=len(confidences),
        )

    def _text_layer_page(self, text: str) -> PageOcr:
        return PageOcr(
            index=0,
            text=text,
            confidence=99.0,
            lines=[],
            low_conf_ratio=0.0,
            line_count=0,
            has_boxes=False,
            y_disorder=0.0,
            source="text_layer",
        )

    def process_pages(
        self,
        file_data: bytes,
        file_type: str,
        ocr_model: str | None = None,
        only: Optional[set[int]] = None,
    ) -> List[PageOcr]:
        """OCR one document, returning per-page results.

        ``only`` restricts recognition to the given 0-based page indices; it is
        how an escalated attempt re-runs just the pages that failed the gate.
        """
        if file_type == "pdf":
            text_layer, has_useful_text = self._extract_pdf_text_layer(file_data)
            if has_useful_text:
                logger.info("Using PDF embedded text layer instead of OCR")
                return [self._text_layer_page(text_layer)]
            images = render_pdf_pages(file_data, dpi=300)
            logger.info("PDF converted to %d images at 300 DPI", len(images))
            pages: List[PageOcr] = []
            for index, image in enumerate(images):
                if only is not None and index not in only:
                    continue
                pages.append(self._page_from_result(index, self._recognize(image, ocr_model)))
            return pages

        image = Image.open(BytesIO(file_data))
        return [self._page_from_result(0, self._recognize(image, ocr_model))]

    def process_image(
        self, image_data: bytes, ocr_model: str | None = None
    ) -> Tuple[str, float, List[Dict[str, Any]]]:
        """Process image bytes and extract text.

        Args:
            image_data: Raw image bytes
            ocr_model: Optional OCR model id pinning this request to one node

        Returns:
            Tuple of (extracted_text, average_confidence, ocr_lines)
        """
        try:
            page = self.process_pages(image_data, "image", ocr_model)[0]
            return page.text, page.confidence, page.lines
        except Exception as e:
            logger.error(f"OCR processing failed: {e}")
            raise

    def _extract_pdf_text_layer(self, pdf_data: bytes) -> tuple[str, bool]:
        """Try to extract embedded text from PDF using invoice_core."""
        return extract_pdf_text_layer(pdf_data)

    def process_pdf(
        self, pdf_data: bytes, ocr_model: str | None = None
    ) -> Tuple[str, float, List[Dict[str, Any]]]:
        """Process PDF and extract text from all pages.

        First tries to extract embedded text layer (faster, more accurate for digital PDFs),
        then falls back to OCR for scanned PDFs.
        """
        try:
            pages = self.process_pages(pdf_data, "pdf", ocr_model)
        except Exception as e:
            logger.error(f"PDF processing failed: {e}")
            raise

        ordered = sorted(pages, key=lambda page: page.index)
        lines: List[Dict[str, Any]] = []
        texts: List[str] = []
        for page in ordered:
            lines.extend(page.lines)
            if page.text:
                texts.append(page.text)
        combined_text = "\n".join(texts)
        counted = [page for page in ordered if page.line_count]
        if counted:
            total = sum(page.line_count for page in counted)
            confidence = sum(page.confidence * page.line_count for page in counted) / total
        else:
            confidence = 99.0 if any(page.source == "text_layer" for page in ordered) else 0.0
        return combined_text, confidence, lines


# Singleton instance
_ocr_service: Optional[OCRService] = None


def get_ocr_service() -> OCRService:
    """Get thread-safe OCRService singleton."""
    global _ocr_service
    if _ocr_service is None:
        with _ocr_lock:
            # Double-check after acquiring lock
            if _ocr_service is None:
                _ocr_service = OCRService()
    return _ocr_service


_PDF_PAGE_LOCK = threading.Lock()


def pdf_page_count(pdf_data: bytes) -> int:
    """Cheap page count for routing; never renders a page."""
    try:
        import pypdfium2 as pdfium

        with _PDF_PAGE_LOCK:
            document = pdfium.PdfDocument(pdf_data)
            try:
                return len(document)
            finally:
                document.close()
    except Exception as exc:  # noqa: BLE001 - routing must not fail the request
        logger.debug("Unable to read PDF page count: %s", exc)
        return 0


# --- Startup registration with the V-Scheduler gateway -----------------------

_REGISTRATION_ATTEMPTS = 10
_REGISTRATION_RETRY_DELAY_SECONDS = 30.0


def register_built_in_ocr_model(settings, token: str) -> bool:
    """Register the bundled OCR endpoint into V-Scheduler (admin action).

    Called at startup with the platform-injected context token, which carries
    admin privileges. Idempotent: an already-registered model only gets its
    scheduler binding released so every caller is admitted.
    """
    base_url = settings.v_scheduler_base_url.strip().rstrip("/")
    # The management API lives at the gateway origin root, not under the
    # inference base: joining /api/v1 onto .../v1 produced /v1/api/v1/... (404).
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[: -len("/v1")]
    mgmt = urlunsplit((parts.scheme, parts.netloc, path, "", "")) + "/api/v1"
    model = settings.v_scheduler_ocr_model.strip()
    native = model.split("/", 1)[1] if "/" in model else model
    protocol = settings.v_scheduler_ocr_protocol.strip().lower() or "paddleocr"
    if protocol == "openai":
        # /v1/ocr routing requires the declared "ocr" endpoint (2026-12-02
        # gateway behavior: the "ocr" capability alone is not enough).
        capabilities, endpoints = ["ocr", "vision"], ["chat_completions", "ocr"]
    elif protocol == "paddleocr":
        capabilities, endpoints = ["ocr"], ["ocr"]
    else:
        logger.warning("Unsupported V-Scheduler OCR protocol: %s", protocol)
        return False
    headers = {"Authorization": f"Bearer {token}"}
    models_payload = [
        {"id": native, "capabilities": capabilities, "endpoints": endpoints}
    ]
    # When the OCR upstream is the local ollama runtime, publish every catalog
    # model installed there under the same upstream. Auto can then address
    # `manual/<tag>` for each of them; a node-backed upstream keeps one model.
    for model_id, _name in registration_models(settings):
        if model_id != native:
            models_payload.append(
                {"id": model_id, "capabilities": capabilities, "endpoints": endpoints}
            )
    with httpx.Client(timeout=_OCR_SERVICE_TIMEOUT_SECONDS) as client:
        upstreams = client.get(f"{mgmt}/upstreams", headers=headers)
        upstreams.raise_for_status()
        upstream_id = ""
        for row in (upstreams.json() or {}).get("upstreams") or []:
            # Match on the name this app owns, never on the model id: several
            # upstreams can expose the same model name, and adopting one of
            # them would rewrite another app's registration.
            if row.get("name") == _OCR_UPSTREAM_NAME:
                upstream_id = row.get("id") or ""
                break
        if not upstream_id:
            registered = client.post(
                f"{mgmt}/upstreams",
                headers=headers,
                json={
                    "name": _OCR_UPSTREAM_NAME,
                    # The built-in endpoint speaks the PaddleX serving
                    # protocol, which the gateway routes natively with
                    # pixel-space polygons.
                    "protocol": protocol,
                    "base_url": settings.v_scheduler_ocr_upstream_url.strip().rstrip("/"),
                    "api_key": get_or_create_endpoint_key(),
                    "models": models_payload,
                },
            )
            if registered.status_code not in (200, 201):
                logger.warning(
                    "V-Scheduler OCR model %s registration failed: HTTP %s %s",
                    model,
                    registered.status_code,
                    registered.text[:200],
                )
                return False
            upstream_id = registered.json().get("id") or ""
            logger.info("Registered V-Scheduler OCR upstream %s (%s)", upstream_id, model)
        else:
            # The endpoint key is regenerated when the app data directory is
            # recreated. Refresh the stored credential so forwarded calls keep
            # authenticating instead of failing with 401.
            refreshed = client.put(
                f"{mgmt}/upstreams/{upstream_id}",
                headers=headers,
                json={
                    "name": _OCR_UPSTREAM_NAME,
                    # Must match the configured protocol: hardcoding "paddleocr"
                    # here made every restart rewrite an openai upstream and
                    # broke OCR until the record was recreated.
                    "protocol": protocol,
                    "base_url": settings.v_scheduler_ocr_upstream_url.strip().rstrip("/"),
                    "api_key": get_or_create_endpoint_key(),
                    # Re-send the model declaration: an upgrade from the CPU
                    # profile leaves the old model id here, and the gateway
                    # resolves `manual/<model>` against exactly this list.
                    "models": models_payload,
                },
            )
            if refreshed.status_code != 200:
                logger.warning(
                    "V-Scheduler OCR model %s key refresh failed: HTTP %s %s",
                    model,
                    refreshed.status_code,
                    refreshed.text[:200],
                )
                return False
        for declared in models_payload:
            release = client.put(
                f"{mgmt}/model-routing",
                headers=headers,
                json={"model_id": f"{upstream_id}/{declared['id']}", "direct": True},
            )
            if release.status_code != 200:
                logger.warning(
                    "V-Scheduler OCR model %s release failed: HTTP %s",
                    declared["id"],
                    release.status_code,
                )
                return False
        logger.info(
            "V-Scheduler OCR upstream %s registered and released (direct): %s",
            upstream_id,
            ", ".join(str(item["id"]) for item in models_payload),
        )
        return True


def schedule_background_registration(settings) -> None:
    """Register the bundled OCR model at startup, without any human step.

    Runs in a daemon thread with retries: on a fresh device the gateway
    container may still be starting when this app comes up.
    """
    if not settings.ocr_uses_v_scheduler():
        return
    token = read_context_token()
    if not token:
        logger.info("No injected VOS context token; OCR registration skipped")
        return
    threading.Thread(
        target=_register_with_retry, args=(settings, token), daemon=True
    ).start()


def _register_with_retry(
    settings, token: str,
    attempts: int = _REGISTRATION_ATTEMPTS,
    delay: float = _REGISTRATION_RETRY_DELAY_SECONDS,
) -> None:
    # GPU weights may take longer than the gateway startup retry window.
    # A subsequent administrator retry can also make this model ready.
    while model_repository(settings) and snapshot()["state"] != "ready":
        time.sleep(delay)
    for attempt in range(1, attempts + 1):
        try:
            if register_built_in_ocr_model(settings, token):
                return
        except Exception as e:
            logger.warning(
                "V-Scheduler OCR registration attempt %d failed: %s", attempt, e
            )
        time.sleep(delay)
    logger.warning(
        "V-Scheduler OCR registration gave up after %d attempts; OCR falls "
        "back to the in-process backend until registration succeeds",
        attempts,
    )


__all__ = [
    "OCRService",
    "FieldExtractor",
    "get_ocr_service",
    "get_field_extractor",
]
