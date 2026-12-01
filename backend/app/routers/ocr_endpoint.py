"""Built-in PaddleOCR serving endpoint (POST /ocr).

Speaks the PaddleX serving protocol so the V-Scheduler gateway can forward
``/v1/ocr`` calls to this app once the upstream self-registers. Authenticated
with the shared endpoint key that doubles as the registered ``api_key``.
"""

import base64
from typing import Any, Dict, Optional

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse

from app.services.ocr_endpoint import get_or_create_endpoint_key
from app.services.ocr_service import get_ocr_service

router = APIRouter()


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
