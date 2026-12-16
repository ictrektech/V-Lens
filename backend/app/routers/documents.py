"""HTTP entry points for generic document extraction and polishing."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from app.auth import current_user
from app.config import get_settings
from app.rate_limit import limiter
from app.routers.nodes import ensure_running_ocr_node
from app.schemas.document import DocumentResult, PolishRequest, PolishResponse
from app.services import ocr_local, ocr_router
from app.services.document_polish_service import (
    PolishRequestError,
    PolishUnavailableError,
    polish_text,
)
from app.services.document_service import (
    DocumentParseError,
    DocumentRequestError,
    extract_document,
    normalize_outputs,
    render_document_page,
)
from app.services.vos_token import access_token_from_headers

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter()

# Parsing is CPU/IO bound. Keep it off the event loop and cap concurrency so a
# batch of large PDFs cannot starve invoice requests.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="document-extract")
_llm_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="document-polish")
_preview_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="document-preview")


def _resolve_ocr_model(model: str, extension: str) -> str | None:
    """Resolve one manual OCR model id to the scheduler model it pins.

    ``auto`` and an empty value leave the configured default in charge. A model
    that is not ready fails the request with the routing error instead of
    degrading to a different model silently.
    """
    value = model.strip()
    if not value or value.lower() == "auto":
        return None
    try:
        plan = ocr_router.plan(
            ocr_router.Task(file_type="pdf" if extension == "pdf" else "image"),
            ocr_local.local_models(get_settings()),
            value,
        )
    except ocr_router.RouteError as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc
    return plan.first.scheduler_model


async def _read_upload(file: UploadFile) -> tuple[str, str, bytes]:
    filename = file.filename or "document"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in settings.allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件类型: {extension or 'unknown'}",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")
    if len(content) > settings.max_file_size:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大，最大支持 {settings.max_file_size // 1024 // 1024}MB",
        )
    return filename, extension, content


@router.post("/extract", response_model=DocumentResult)
@limiter.limit("10/minute")
async def extract(
    request: Request,
    file: UploadFile = File(...),
    outputs: str = Form("text,layout"),
    ocr_node: str = Form(""),
    model: str = Form("auto"),
    _user: str = Depends(current_user),
) -> DocumentResult:
    """Extract text, tables and layout from one PDF or image.

    ``model`` pins recognition to an OCR model id from ``/api/invoices/ocr-models``
    (``auto`` uses the configured default); ``ocr_node`` keeps its node-specific
    selection and takes precedence.
    """
    filename, extension, content = await _read_upload(file)

    ocr_model = None
    if ocr_node:
        node = await ensure_running_ocr_node(ocr_node)
        ocr_model = node["model_id"]
    else:
        ocr_model = await asyncio.to_thread(_resolve_ocr_model, model, extension)

    try:
        selected = normalize_outputs(outputs)
    except DocumentRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            _executor,
            extract_document,
            content,
            filename,
            extension,
            selected,
            ocr_model,
        )
    except DocumentRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DocumentParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        logger.exception("unexpected document extraction failure filename=%s", filename)
        raise HTTPException(status_code=500, detail="文档解析服务异常")

    logger.info(
        "document extracted id=%s pages=%s engine=%s elapsed_ms=%s",
        result.document_id[:12],
        result.meta.page_count,
        result.meta.engine,
        result.meta.elapsed_ms,
    )
    return result


@router.post("/preview")
@limiter.limit("60/minute")
async def preview(
    request: Request,
    file: UploadFile = File(...),
    page: int = Form(1),
    dpi: int = Form(120),
    _user: str = Depends(current_user),
):
    """Render one page as PNG so the UI can overlay normalized bbox blocks."""
    _filename, extension, content = await _read_upload(file)
    if page < 1:
        raise HTTPException(status_code=400, detail="页码必须从 1 开始")

    loop = asyncio.get_running_loop()
    try:
        png = await loop.run_in_executor(
            _preview_executor,
            render_document_page,
            content,
            extension,
            page,
            dpi,
        )
    except DocumentRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DocumentParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        logger.exception("document preview failed extension=%s page=%s", extension, page)
        raise HTTPException(status_code=500, detail="页面预览生成失败")

    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.post("/polish", response_model=PolishResponse)
@limiter.limit("10/minute")
async def polish(
    request: Request,
    payload: PolishRequest,
    _user: str = Depends(current_user),
) -> PolishResponse:
    """Conservatively polish OCR text through the active LLM/V-Scheduler provider."""
    access_token = access_token_from_headers(request.headers)
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            _llm_executor,
            polish_text,
            payload.text,
            payload.mode,
            access_token,
        )
    except PolishRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PolishUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception:
        logger.exception("unexpected document polish failure")
        raise HTTPException(status_code=500, detail="文本润色服务异常")

    logger.info(
        "document polished provider=%s chunks=%s changed=%s elapsed_ms=%s",
        result.provider,
        result.chunks,
        result.changed,
        result.elapsed_ms,
    )
    return PolishResponse(
        text=result.text,
        changed=result.changed,
        provider=result.provider,
        model=result.model,
        chunks=result.chunks,
        warnings=result.warnings,
        elapsed_ms=result.elapsed_ms,
    )
