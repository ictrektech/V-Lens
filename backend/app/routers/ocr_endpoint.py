"""Built-in PaddleOCR serving endpoint (POST /ocr).

Speaks the PaddleX serving protocol so the V-Scheduler gateway can forward
``/v1/ocr`` calls to this app once the upstream self-registers. Authenticated
with the shared endpoint key that doubles as the registered ``api_key``.
"""

import asyncio
import base64
import binascii
import logging
from io import BytesIO
from typing import Any, Dict, Optional

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError

from app.config import get_settings
from app.services import scheduler_admin

from app.services.ocr_endpoint import get_or_create_endpoint_key
from app.services.ocr_service import get_ocr_service

router = APIRouter()
logger = logging.getLogger(__name__)

_AUTO_MODEL = "v-lens-auto"
_AUTO_ORIGIN = "http://v-lens:18080/ocr-auto"
_AUTO_INTERVAL_SECONDS = 30
_AUTO_LEASE_SECONDS = 90
_AUTO_MAX_IMAGE_BYTES = 10 * 1024 * 1024



def _authorize(authorization: Optional[str]) -> None:
    expected = f"Bearer {get_or_create_endpoint_key()}"
    if not authorization or authorization.strip() != expected:
        raise HTTPException(status_code=401, detail="invalid ocr endpoint key")


@router.post("/ocr")
def serve_ocr(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(default=None),
):
    """PaddleX-compatible OCR inference over base64 images (and PDFs)."""
    _authorize(authorization)
    encoded = str(payload.get("file") or "")
    if not encoded:
        raise HTTPException(status_code=400, detail="file is required")
    try:
        content = base64.b64decode(encoded)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="file must be base64") from exc
    if not content:
        raise HTTPException(status_code=400, detail="file is empty")

    service = get_ocr_service()
    if payload.get("fileType", 1) == 0 or content[:5] == b"%PDF-":
        _raw_text, _confidence, lines = service.process_pdf(content)
    else:
        _raw_text, _confidence, lines = service.process_image(content)

    texts, polys, scores = [], [], []
    for line in lines:
        bbox = line.get("bbox")
        if not bbox:
            continue
        texts.append(line["text"])
        polys.append([[float(p[0]), float(p[1])] for p in bbox])
        scores.append(float(line["confidence"]) / 100.0)

    return JSONResponse({
        "logId": str(payload.get("logId") or "0"),
        "errorCode": 0,
        "errorMsg": "Success",
        "result": {
            "ocrResults": [
                {
                    "prunedResult": {
                        "rec_texts": texts,
                        "rec_polys": polys,
                        "rec_scores": scores,
                    }
                }
            ]
        },
    })


@router.post(
    "/ocr-auto/ocr",
    summary="Run V-Lens Auto / 执行 V-Lens 自动 OCR",
    description=(
        "Internal PaddleX-compatible endpoint for V-Scheduler. Requires the registered "
        "backend bearer key. Accepts one Base64 PNG, JPEG or WebP in file, up to 10 MiB "
        "decoded, with fileType=1. The gateway forwards an optional caller credential "
        "for concrete model calls. Returns rec_texts, optional pixel rec_polys and "
        "optional confidence rec_scores. Use POST /v1/ocr with model=v-lens-auto. "
        "Installed Ollama tags are Auto candidates only when that Ollama also serves the configured OCR upstream. "
        "V-Scheduler 内部适配接口，外部调用使用统一 OCR 网关。"
        "仅当配置的 OCR 上游使用同一 Ollama 时，Auto 才会选择本机 Ollama 标签。"
    ),
    responses={
        400: {"description": "Invalid Base64 or image / 图片或编码无效"},
        401: {"description": "Invalid endpoint bearer / 内部凭证无效"},
        413: {"description": "Image exceeds the size limit / 图片过大"},
        415: {"description": "Unsupported image format / 不支持的图片格式"},
        503: {"description": "OCR cascade unavailable / OCR 级联暂不可用"},
    },
)
async def serve_auto_ocr(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(default=None),
    x_vscheduler_ocr_caller: Optional[str] = Header(default=None),
):
    _authorize(authorization)
    encoded = payload.get("file")
    if payload.get("fileType", 1) != 1:
        raise HTTPException(status_code=415, detail="An image is required")
    if not isinstance(encoded, str) or not encoded:
        raise HTTPException(status_code=400, detail="file is required")
    byte_limit = min(get_settings().max_file_size, _AUTO_MAX_IMAGE_BYTES)
    if len(encoded) > ((byte_limit + 2) // 3) * 4:
        raise HTTPException(status_code=413, detail="image is too large")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status_code=400, detail="file must be base64") from exc
    if len(content) > byte_limit:
        raise HTTPException(status_code=413, detail="image is too large")
    try:
        with Image.open(BytesIO(content)) as image:
            kind = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}.get(image.format)
            if kind is None:
                raise HTTPException(status_code=415, detail="unsupported image format")
            image.verify()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise HTTPException(status_code=400, detail="invalid image") from exc

    from app.services.invoice_service import run_ocr_pipeline

    try:
        outcome = await run_ocr_pipeline(
            content, kind, ocr_mode="auto", access_token=x_vscheduler_ocr_caller
        )
    except Exception as exc:
        logger.warning("V-Lens Auto OCR failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="OCR cascade unavailable") from exc

    # Keep all recognized text, including lines from vision models that do
    # not return geometry. Match each metadata line to one occurrence.
    lines_by_text: dict[str, list] = {}
    for line in reversed(outcome.lines):
        lines_by_text.setdefault(line["text"], []).append(line)
    texts, polygons, scores = [], [], []
    for text in outcome.raw_text.splitlines():
        if not text.strip():
            continue
        siblings = lines_by_text.get(text)
        line = siblings.pop() if siblings else {}
        bbox = line.get("bbox")
        confidence = line.get("confidence")
        texts.append(text)
        polygons.append(bbox or None)
        scores.append(
            confidence / 100 if isinstance(confidence, (int, float)) and 0 <= confidence <= 100
            else None
        )
    return {
        "logId": str(payload.get("logId") or "0"),
        "errorCode": 0,
        "errorMsg": "Success",
        "result": {"ocrResults": [{"prunedResult": {
            "rec_texts": texts, "rec_polys": polygons, "rec_scores": scores,
        }}]},
    }


async def reconcile_auto_registration() -> None:
    """Publish at startup, then renew or recover the gateway lease."""
    registered = False
    failure = None
    while True:
        try:
            base = scheduler_admin.gateway_base()
            payload = {
                "service_id": _AUTO_MODEL,
                "name": "V-Lens Auto",
                "base_url": _AUTO_ORIGIN,
                "protocol": "paddleocr",
                "api_key": get_or_create_endpoint_key(),
                "heartbeat_timeout_seconds": _AUTO_LEASE_SECONDS,
                "scheduler": {"mode": "direct"},
                "models": [{"id": _AUTO_MODEL, "capabilities": ["ocr"], "endpoints": ["ocr"]}],
            }
            path = f"registrations/registered-{_AUTO_MODEL}/heartbeat" if registered else "registrations"
            await scheduler_admin.request("POST", path, payload, base=base)
            if not registered:
                logger.info("V-Scheduler OCR model v-lens-auto registered")
            registered = True
            failure = None
        except HTTPException as exc:
            if failure != exc.status_code:
                logger.warning("V-Lens Auto registration failed: HTTP %s", exc.status_code)
            registered = False
            failure = exc.status_code
        await asyncio.sleep(_AUTO_INTERVAL_SECONDS)
