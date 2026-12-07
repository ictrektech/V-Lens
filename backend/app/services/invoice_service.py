"""Invoice processing service."""

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from typing import Dict, Any, List, Tuple, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

from PIL import Image
import numpy as np
from app.models.invoice import Invoice, OcrResult, LlmResult, ParsingDiff, InvoiceStatus
from app.services import ocr_fleet, ocr_local, ocr_router
from app.services.ocr_service import (
    PageOcr,
    get_ocr_service,
    get_field_extractor,
    pdf_page_count,
)
from app.services.vos_token import reset_vos_token, set_vos_token
from app.services.llm_service import get_llm_service
from app.auth import tenant_filter
from app.config import get_settings
from invoice_core.parsers.pdf_text import extract_pdf_field_bboxes, render_pdf_pages
from invoice_core.reconcile import (
    COMPARABLE_FIELDS,
    NUMERIC_FIELDS,
    _compare_and_resolve,
    _normalize_value,
    _values_are_equal,
)

logger = logging.getLogger(__name__)
settings = get_settings()

# Quality-gate field sets. The routing module is domain-free; the invoice
# domain owns which fields its document gate checks.
GATE_KEY_FIELDS: tuple[str, ...] = (
    "invoice_number",
    "issue_date",
    "total_with_tax",
    "buyer_name",
    "buyer_tax_id",
    "seller_name",
    "seller_tax_id",
    "item_name",
)
GATE_NUMERIC_FIELDS: tuple[str, ...] = ("total_with_tax", "amount", "tax_amount")
# Fields every invoice prints.  Two or more missing means the model missed the
# header instead of the invoice being blank there, so the gate may escalate
# without a witness vision pass.
GATE_MANDATORY_FIELDS: tuple[str, ...] = ("invoice_number", "issue_date", "total_with_tax")

# Separate thread pools for OCR and LLM to maximize throughput
# OCR is CPU-bound (image processing), LLM is I/O-bound (API calls)
# Using separate pools prevents one from blocking the other
_ocr_executor = ThreadPoolExecutor(max_workers=settings.ocr_max_workers)
_llm_executor = ThreadPoolExecutor(max_workers=settings.llm_max_workers)
logger.info(f"Initialized thread pools: OCR={settings.ocr_max_workers}, LLM={settings.llm_max_workers}")


def _reset_extracted_fields(invoice: Invoice) -> None:
    """Reset extracted fields to avoid stale values on reprocess."""
    for field_name in COMPARABLE_FIELDS:
        setattr(invoice, field_name, None)


def _analyze_task(file_data: bytes, file_type: str) -> ocr_router.Task:
    """Cheap, non-OCR features that decide where Auto starts.

    Deliberately avoids guessing "table" or "handwriting" from pixels: a wrong
    guess is worse than starting fast and letting the quality gate escalate.
    """
    if file_type == "pdf":
        return ocr_router.Task(pages=pdf_page_count(file_data) or 1, file_type="pdf")
    try:
        with Image.open(BytesIO(file_data)) as image:
            width, height = image.size
            sample = image.convert("L")
            sample.thumbnail((800, 800))
            pixels = np.asarray(sample, dtype=np.float32)
        blurry = False
        if pixels.size:
            laplacian = (
                4 * pixels[1:-1, 1:-1]
                - pixels[:-2, 1:-1]
                - pixels[2:, 1:-1]
                - pixels[1:-1, :-2]
                - pixels[1:-1, 2:]
            )
            if laplacian.size:
                blurry = float(laplacian.var()) < 50.0
        return ocr_router.Task(
            pages=1,
            file_type="image",
            low_resolution=max(width, height) < 1200,
            blurry=blurry,
        )
    except Exception as exc:  # noqa: BLE001 - routing falls back to defaults
        logger.debug("Unable to inspect image for routing: %s", exc)
        return ocr_router.Task(pages=1, file_type="image")


def _resolve_mode(ocr_model: str | None, mode: str | None) -> tuple[str, str | None]:
    """Return ``(mode, manual_model)`` for one processing request.

    Explicit request values win; without them a persisted node selection is
    honoured, otherwise Auto is the default.
    """
    explicit = (mode or "").strip().lower()
    if ocr_model:
        return "manual", ocr_model
    if explicit == "manual":
        return "manual", ocr_local.configured_model(settings) or None
    if explicit == "auto":
        return "auto", None
    if settings.v_scheduler_ocr_override_model.strip():
        return "manual", settings.v_scheduler_ocr_override_model.strip()
    return "auto", None


def build_plan(
    file_data: bytes,
    file_type: str,
    ocr_model: str | None,
    mode: str | None,
) -> tuple[ocr_router.Plan, str]:
    """Analyse the document and choose the OCR chain (safe to run in a thread)."""
    task = _analyze_task(file_data, file_type)
    resolved_mode, manual = _resolve_mode(ocr_model, mode)
    # Auto Plus: candidates are instances (model x node), not just local models.
    plan = ocr_router.plan(task, ocr_fleet.instances(settings), manual)
    return plan, resolved_mode


def _attempt_pages(
    file_data: bytes,
    file_type: str,
    scheduler_model: str | None,
    only: set[int] | None,
    access_token: str | None = None,
) -> List[PageOcr]:
    # run_in_executor does not copy context variables, so a caller's VOS token
    # must be bound inside the worker thread for V-Scheduler OCR permissions.
    if not access_token:
        return get_ocr_service().process_pages(file_data, file_type, scheduler_model, only)
    handle = set_vos_token(access_token)
    try:
        return get_ocr_service().process_pages(file_data, file_type, scheduler_model, only)
    finally:
        reset_vos_token(handle)


def _page_metrics(page: PageOcr) -> ocr_router.PageMetrics:
    return ocr_router.PageMetrics(
        index=page.index,
        text=page.text,
        confidence=page.confidence,
        low_conf_ratio=page.low_conf_ratio,
        line_count=page.line_count,
        has_boxes=page.has_boxes,
        y_disorder=page.y_disorder,
        source=page.source,
        scored_lines=page.scored_lines,
    )


def _merge_pages(pages: Dict[int, PageOcr]) -> List[PageOcr]:
    return [pages[index] for index in sorted(pages)]


def _merge_ocr_output(pages: List[PageOcr]) -> Tuple[str, Optional[float], List[Dict[str, Any]]]:
    lines: List[Dict[str, Any]] = []
    texts: List[str] = []
    for page in pages:
        lines.extend(page.lines)
        if page.text:
            texts.append(page.text)
    counted = [page for page in pages if page.scored_lines]
    if counted:
        total = sum(page.scored_lines for page in counted)
        confidence = sum(page.confidence * page.scored_lines for page in counted) / total
    elif any(page.source == "text_layer" for page in pages):
        confidence = 99.0
    else:
        confidence = None
    return "\n".join(texts), confidence, lines


def _attempt_record(
    model,
    pages: List[PageOcr],
    requested: set[int] | None,
    signals: List[str],
) -> Dict[str, Any]:
    counted = [page for page in pages if page.scored_lines]
    total = sum(page.scored_lines for page in counted)
    confidence = (
        round(sum(page.confidence * page.scored_lines for page in counted) / total, 1)
        if total
        else None
    )
    return {
        "model": model.model_id,
        "name": model.name,
        "role": model.role,
        "scheduler_model": model.scheduler_model,
        "pages": sorted(page.index + 1 for page in pages),
        "requested_pages": sorted(index + 1 for index in requested) if requested else [],
        "confidence": confidence,
        "signals": signals,
        "adopted": True,
    }


def _extract_from_pages(
    pages: List[PageOcr],
) -> Tuple[str, Optional[float], Dict[str, Any], List[Dict[str, Any]]]:
    raw_text, confidence, ocr_lines = _merge_ocr_output(pages)
    ocr_fields = get_field_extractor().extract_fields(raw_text, ocr_lines)
    return raw_text, confidence, ocr_fields, ocr_lines


def _quality(fields: Dict[str, Any], raw_text: str) -> tuple[int, int]:
    """Rank attempts: more key fields first, then more recognised text.

    An "upgrade" is not automatically better: a precise model can return
    structured tokens or noisier text.  Keeping the better attempt prevents a
    regression that the user would otherwise have to find manually.
    """
    usable = sum(1 for field in GATE_KEY_FIELDS if fields.get(field))
    return usable, len(raw_text.strip())


def _build_image_field_bboxes(
    ocr_lines: List[Dict[str, Any]],
    fields: Dict[str, Any],
    image_size: Tuple[int, int],
) -> Dict[str, List[float]]:
    """Map extracted field values back to normalized OCR line boxes.

    Returns an entry for every comparable field. Fields without a matching OCR
    line get an empty list so the frontend does not fall back to its generic
    e-invoice template box for that field.
    """
    width, height = image_size
    bboxes: Dict[str, List[float]] = {field: [] for field in COMPARABLE_FIELDS}
    if not width or not height or not ocr_lines:
        return bboxes

    def normalize(value: Any) -> str:
        return re.sub(r"[\s:：,，。、；;()（）\[\]【】\-—_/\\]+", "", str(value)).lower()

    candidates: Dict[str, List[str]] = {}
    for field in COMPARABLE_FIELDS:
        value = fields.get(field)
        if value in (None, ""):
            continue
        values = [str(value)]
        if field == "issue_date":
            match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(value))
            if match:
                year, month, day = match.groups()
                values.append(f"{year}年{int(month)}月{int(day)}日")
        candidates[field] = [normalize(v) for v in values if normalize(v)]

    for field, needles in candidates.items():
        best_line = None
        best_score = 0
        for line in ocr_lines:
            text = normalize(line.get("text"))
            if not text:
                continue
            score = max((len(needle) for needle in needles if needle in text), default=0)
            if score > best_score:
                best_score = score
                best_line = line
        if best_line is None:
            continue

        bbox = best_line.get("bbox")
        if not isinstance(bbox, list) or len(bbox) < 4:
            continue
        xs = [float(p[0]) for p in bbox if isinstance(p, (list, tuple)) and len(p) >= 2]
        ys = [float(p[1]) for p in bbox if isinstance(p, (list, tuple)) and len(p) >= 2]
        if not xs or not ys:
            continue
        bboxes[field] = [
            round(max(0.0, min(1.0, min(xs) / width)), 4),
            round(max(0.0, min(1.0, min(ys) / height)), 4),
            round(max(0.0, min(1.0, max(xs) / width)), 4),
            round(max(0.0, min(1.0, max(ys) / height)), 4),
        ]

    return bboxes


def _run_llm_vision(file_data: bytes, file_type: str, access_token: Optional[str] = None) -> Dict[str, Any]:
    """Bind the caller's VOS token for the duration of one LLM call."""
    handle = set_vos_token(access_token)
    try:
        return _run_llm_vision_inner(file_data, file_type)
    finally:
        reset_vos_token(handle)


def _run_llm_vision_inner(file_data: bytes, file_type: str) -> Dict[str, Any]:
    """Run LLM vision parsing in a separate thread.

    Args:
        file_data: Raw file bytes
        file_type: File type (pdf, jpg, png, etc.)

    Returns:
        Dictionary of extracted fields
    """
    llm_service = get_llm_service()

    if not llm_service.is_available or not llm_service.supports_vision():
        return {}

    # Determine MIME type
    mime_map = {
        'pdf': 'application/pdf',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
    }
    mime_type = mime_map.get(file_type, 'image/png')

    # For PDF, we need to convert first page to image
    if file_type == 'pdf':
        try:
            from io import BytesIO

            # Use higher DPI (300) for better text recognition in PDFs
            # Some PDFs have text rendered as graphics which need higher resolution
            images = render_pdf_pages(file_data, dpi=300, first_page=1, last_page=1)
            if images:
                # Convert PIL Image to bytes with high quality
                buffer = BytesIO()
                images[0].save(buffer, format='PNG', optimize=False)
                file_data = buffer.getvalue()
                mime_type = 'image/png'
                logger.info(f"PDF converted to image: {images[0].size[0]}x{images[0].size[1]} pixels, {len(file_data)} bytes")
            else:
                logger.warning("Failed to convert PDF to image for LLM vision")
                return {}
        except Exception as e:
            logger.error(f"PDF to image conversion failed: {e}")
            return {}

    return llm_service.parse_invoice_from_image(file_data, mime_type)


def _has_meaningful_fields(fields: Dict[str, Any]) -> bool:
    """Check if parsed fields contain any meaningful values."""
    if not fields:
        return False
    for value in fields.values():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return True
    return False


# An invoice can be reprocessed from several entry points (upload, /process,
# batch-reprocess). Two concurrent runs both clear and then insert the unique
# ocr_results / llm_results row, so the second one dies on a duplicate key and
# the invoice appears stuck. Serialize processing per invoice.
_processing_locks: Dict[int, asyncio.Lock] = {}


def _processing_lock(invoice_id: int) -> asyncio.Lock:
    lock = _processing_locks.get(invoice_id)
    if lock is None:
        lock = asyncio.Lock()
        _processing_locks[invoice_id] = lock
    return lock


@dataclass
class OcrPipelineResult:
    raw_text: str
    confidence: Optional[float]
    fields: Dict[str, Any]
    lines: List[Dict[str, Any]]
    routing: Dict[str, Any]
    model_id: str


async def run_ocr_pipeline(
    file_data: bytes,
    file_type: str,
    *,
    ocr_model: Optional[str] = None,
    ocr_mode: Optional[str] = None,
    llm_task=None,
    access_token: Optional[str] = None,
) -> OcrPipelineResult:
    """Run Auto/manual OCR with page-level escalation and return the evidence.

    Kept free of database access so the routing, gate and escalation behaviour
    can be exercised with fake OCR output.
    """
    loop = asyncio.get_running_loop()
    try:
        plan, mode = await loop.run_in_executor(
            _ocr_executor, build_plan, file_data, file_type, ocr_model, ocr_mode
        )
    except Exception:
        if llm_task is not None:
            llm_task.cancel()
        raise
    logger.info("OCR plan: %s", plan.reason)

    page_results: Dict[int, PageOcr] = {}
    attempts: List[Dict[str, Any]] = []
    used_models: List[str] = []

    current = plan.first
    attempt = _attempt_pages
    if access_token:
        def attempt(data, kind, model, only):
            return _attempt_pages(data, kind, model, only, access_token)
    first_pages = await loop.run_in_executor(
        _ocr_executor,
        attempt,
        file_data,
        file_type,
        current.scheduler_model,
        None,
    )
    ocr_local.mark_used(current.scheduler_model)
    used_models.append(current.model_id)
    page_results.update({page.index: page for page in first_pages})

    page_signals: List[str] = []
    hard_pages: List[int] = []
    soft_pages: List[int] = []
    for page in first_pages:
        outcome, reason = ocr_router.page_verdict(_page_metrics(page))
        if outcome == "hard":
            hard_pages.append(page.index)
            page_signals.append(f"第{page.index + 1}页：{reason}")
        elif outcome == "soft":
            soft_pages.append(page.index)
            page_signals.append(f"第{page.index + 1}页：{reason}")
    attempts.append(_attempt_record(current, first_pages, None, page_signals))

    raw_text, confidence, ocr_fields, ocr_lines = await loop.run_in_executor(
        _ocr_executor, _extract_from_pages, _merge_pages(page_results)
    )

    # Page-level model failures are actionable without the LLM witness:
    # spend the second attempt on just those pages.
    max_attempts = max(1, settings.ocr_auto_max_attempts)
    next_candidate = ocr_router.next_model(plan, used_models)
    if hard_pages and next_candidate and mode != "manual" and len(attempts) < max_attempts:
        upgraded = await loop.run_in_executor(
            _ocr_executor,
            attempt,
            file_data,
            file_type,
            next_candidate.scheduler_model,
            set(hard_pages),
        )
        ocr_local.mark_used(next_candidate.scheduler_model)
        signals = [f"升级重跑第{index + 1}页" for index in sorted({p.index for p in upgraded})]
        page_results.update({page.index: page for page in upgraded})
        attempts.append(_attempt_record(next_candidate, upgraded, set(hard_pages), signals))
        used_models.append(next_candidate.model_id)
        raw_text, confidence, ocr_fields, ocr_lines = await loop.run_in_executor(
            _ocr_executor, _extract_from_pages, _merge_pages(page_results)
        )

    llm_fields = await llm_task if llm_task is not None else {}

    def _verdict(fields: Dict[str, Any], conf: Optional[float], manual: bool) -> ocr_router.Verdict:
        return ocr_router.document_verdict(
            fields,
            llm_fields,
            conf,
            key_fields=GATE_KEY_FIELDS,
            numeric_fields=GATE_NUMERIC_FIELDS,
            mandatory_fields=GATE_MANDATORY_FIELDS,
            manual=manual,
        )

    # Document-level gate: only escalate when a second channel proves the
    # missing field is actually readable on the page.  The candidate is picked
    # here so a page-level upgrade does not starve this slot: the next model
    # in the chain serves the witness-driven read.
    verdict = _verdict(ocr_fields, confidence, mode == "manual")
    escalated_for_document = False
    baseline = (raw_text, confidence, dict(ocr_fields), ocr_lines, dict(page_results))
    doc_candidate = ocr_router.next_model(plan, used_models)
    if (
        verdict.escalate
        and doc_candidate
        and mode != "manual"
        and len(attempts) < max_attempts
    ):
        escalated_for_document = True
        # The host GPU holds one OCR model at a time; free the first one so the
        # upgrade does not queue behind a swap it caused.
        get_ocr_service().release_local_model(used_models[-1])
        target_pages = set(soft_pages) | set(hard_pages) or {
            page.index for page in _merge_pages(page_results)
        }
        upgraded = await loop.run_in_executor(
            _ocr_executor,
            attempt,
            file_data,
            file_type,
            doc_candidate.scheduler_model,
            target_pages,
        )
        ocr_local.mark_used(doc_candidate.scheduler_model)
        signals = [verdict.reason] + [
            f"升级重跑第{index + 1}页" for index in sorted({p.index for p in upgraded})
        ]
        page_results.update({page.index: page for page in upgraded})
        attempts.append(_attempt_record(doc_candidate, upgraded, target_pages, signals))
        used_models.append(doc_candidate.model_id)
        raw_text, confidence, ocr_fields, ocr_lines = await loop.run_in_executor(
            _ocr_executor, _extract_from_pages, _merge_pages(page_results)
        )
        verdict = _verdict(ocr_fields, confidence, False)

    if escalated_for_document and _quality(ocr_fields, raw_text) <= _quality(
        baseline[2], baseline[0]
    ):
        # Not strictly better (equal results still cost an extra model load);
        # keep the first attempt and record that Auto tried the upgrade.
        raw_text, confidence, ocr_fields, ocr_lines, page_results = baseline
        attempts[-1]["adopted"] = False
        attempts[-1]["signals"].append("升级结果更差，已保留原结果")
        verdict = _verdict(ocr_fields, confidence, mode == "manual")

    from app.services.ocr_service import effective_ocr_model

    adopted = next(
        (attempt for attempt in reversed(attempts) if attempt.get("adopted", True)),
        attempts[-1],
    )
    model_id = (
        adopted["scheduler_model"]
        or plan.first.scheduler_model
        or effective_ocr_model(settings)
    )
    routing = {
        "mode": mode,
        "reason": plan.reason,
        "task": {
            "pages": plan.task.pages,
            "file_type": plan.task.file_type,
            "low_resolution": plan.task.low_resolution,
            "blurry": plan.task.blurry,
            "hint": plan.task.hint,
        },
        "chain": [model.model_id for model in plan.chain],
        "started": plan.first.model_id,
        "escalated": len(attempts) > 1 and attempts[-1].get("adopted", True),
        "upgrade_rejected": any(not item.get("adopted", True) for item in attempts),
        "attempts": attempts,
        "verdict": {
            "ok": verdict.ok,
            "escalate": verdict.escalate,
            "reason": verdict.reason,
            "missing": list(verdict.missing),
        },
    }
    return OcrPipelineResult(
        raw_text=raw_text,
        confidence=confidence,
        fields=ocr_fields,
        lines=ocr_lines,
        routing=routing,
        model_id=model_id,
    )


EXTRACT_FIELDS: tuple[str, ...] = (
    "invoice_number",
    "invoice_code",
    "issue_date",
    "buyer_name",
    "buyer_tax_id",
    "seller_name",
    "seller_tax_id",
    "item_name",
    "amount",
    "tax_rate",
    "tax_amount",
    "total_with_tax",
)


def detect_invoice_type(text: str, fields: Dict[str, Any]) -> Optional[str]:
    """Read the invoice title; this is recognition evidence, not a workflow decision."""
    haystack = "\n".join(
        str(value) for value in (text, fields.get("item_name"), fields.get("total_with_tax")) if value
    )
    total = str(fields.get("total_with_tax") or fields.get("amount") or "").strip()
    if "红字" in haystack or total.startswith("-"):
        return "红字发票"
    if "增值税专用发票" in haystack or "专用发票" in haystack:
        return "专用发票"
    if "普通发票" in haystack:
        return "普通发票"
    return None


async def extract_invoice_local(
    file_data: bytes,
    file_type: str,
    access_token: Optional[str] = None,
    ocr_model: Optional[str] = None,
) -> Dict[str, Any]:
    """Recognise one invoice with the local OCR chain only.

    Never calls an LLM and never decides what the caller should do next. The
    response carries fields, confidence, missing fields and recognition
    metadata; retry, escalation and fallback belong to the caller.
    """
    started = time.monotonic()
    manual = (ocr_model or "").strip()
    outcome = await run_ocr_pipeline(
        file_data,
        file_type,
        access_token=access_token,
        ocr_model=manual if manual and manual.lower() != "auto" else None,
        ocr_mode="manual" if manual and manual.lower() != "auto" else "auto",
    )
    fields: Dict[str, Any] = {name: outcome.fields.get(name) for name in EXTRACT_FIELDS}
    fields["invoice_type"] = detect_invoice_type(outcome.raw_text, outcome.fields)
    total = str(fields.get("total_with_tax") or fields.get("amount") or "").strip()
    fields["is_red"] = fields["invoice_type"] == "红字发票" or total.startswith("-")
    # The routing pass already counted PDF pages; reuse it instead of opening
    # the file again inside the event loop.
    pages = outcome.routing.get("task", {}).get("pages")
    fields["page_count"] = int(pages) if isinstance(pages, (int, float)) and pages > 0 else 1
    missing = [name for name in GATE_KEY_FIELDS if not fields.get(name)]
    confidence = outcome.confidence
    return {
        "invoice": fields,
        "confidence": round(confidence / 100, 3) if confidence is not None else None,
        "confidence_percent": confidence,
        "missing_fields": missing,
        "meta": {
            "engine": outcome.model_id,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        },
    }


async def process_invoice(
    invoice_id: int,
    db: AsyncSession,
    user_id: str,
    access_token: Optional[str] = None,
    ocr_model: Optional[str] = None,
    ocr_mode: Optional[str] = None,
) -> bool:
    async with _processing_lock(invoice_id):
        return await _process_invoice(
            invoice_id, db, user_id, access_token, ocr_model, ocr_mode
        )


async def _process_invoice(
    invoice_id: int,
    db: AsyncSession,
    user_id: str,
    access_token: Optional[str] = None,
    ocr_model: Optional[str] = None,
    ocr_mode: Optional[str] = None,
) -> bool:
    """Process an invoice: run OCR and LLM vision in parallel, then compare results.

    This function runs OCR and LLM vision parsing in parallel for better performance
    and more accurate results. The LLM analyzes the image directly instead of
    relying on OCR text.

    Args:
        invoice_id: ID of the invoice to process
        db: Database session

    Returns:
        True if processing succeeded, False otherwise
    """
    try:
        # Get invoice (tenant-scoped: an invoice id alone must never cross tenants)
        query = select(Invoice).where(
            Invoice.id == invoice_id,
            tenant_filter(Invoice, user_id),
        )
        result = await db.execute(query)
        invoice = result.scalar_one_or_none()

        if not invoice:
            logger.error(f"Invoice {invoice_id} not found")
            return False

        # Delete existing OCR, LLM, and diff results for reprocessing
        await db.execute(delete(ParsingDiff).where(ParsingDiff.invoice_id == invoice_id))
        await db.execute(delete(LlmResult).where(LlmResult.invoice_id == invoice_id))
        await db.execute(delete(OcrResult).where(OcrResult.invoice_id == invoice_id))
        logger.info(f"Cleared existing processing results for invoice {invoice_id}")

        # Route first (cheap, no OCR), then run the vision model in parallel.
        loop = asyncio.get_running_loop()
        llm_task = loop.run_in_executor(
            _llm_executor, _run_llm_vision, invoice.file_data, invoice.file_type, access_token
        )
        outcome = await run_ocr_pipeline(
            invoice.file_data,
            invoice.file_type,
            ocr_model=ocr_model,
            ocr_mode=ocr_mode,
            llm_task=llm_task,
            access_token=access_token,
        )
        raw_text = outcome.raw_text
        confidence = outcome.confidence
        ocr_fields = outcome.fields
        ocr_lines = outcome.lines
        routing = outcome.routing
        llm_fields = await llm_task
        has_llm = _has_meaningful_fields(llm_fields)

        logger.info(f"OCR completed: {len(ocr_fields)} fields extracted")
        logger.info(f"LLM vision completed: {len(llm_fields)} fields extracted (has_llm={has_llm})")

        used_ocr_model = outcome.model_id
        ocr_result = OcrResult(
            invoice_id=invoice_id,
            raw_text=raw_text,
            model_id=used_ocr_model,
            routing=routing,
            invoice_number=ocr_fields.get('invoice_number'),
            issue_date=ocr_fields.get('issue_date'),
            buyer_name=ocr_fields.get('buyer_name'),
            buyer_tax_id=ocr_fields.get('buyer_tax_id'),
            seller_name=ocr_fields.get('seller_name'),
            seller_tax_id=ocr_fields.get('seller_tax_id'),
            item_name=ocr_fields.get('item_name'),
            total_with_tax=ocr_fields.get('total_with_tax'),
            amount=ocr_fields.get('amount'),
            tax_amount=ocr_fields.get('tax_amount'),
            tax_rate=ocr_fields.get('tax_rate'),
        )
        db.add(ocr_result)

        # Save LLM result if available
        if has_llm:
            llm_result = LlmResult(
                invoice_id=invoice_id,
                invoice_number=llm_fields.get('invoice_number'),
                issue_date=llm_fields.get('issue_date'),
                buyer_name=llm_fields.get('buyer_name'),
                buyer_tax_id=llm_fields.get('buyer_tax_id'),
                seller_name=llm_fields.get('seller_name'),
                seller_tax_id=llm_fields.get('seller_tax_id'),
                item_name=llm_fields.get('item_name'),
                total_with_tax=llm_fields.get('total_with_tax'),
                amount=llm_fields.get('amount'),
                tax_amount=llm_fields.get('tax_amount'),
                tax_rate=llm_fields.get('tax_rate'),
            )
            db.add(llm_result)
        else:
            logger.info(f"LLM vision not available - invoice {invoice_id} using OCR-only flow")

        # Compare OCR and LLM results, create diffs
        final_fields, diffs = _compare_and_resolve(ocr_fields, llm_fields, has_llm)

        # Clear extracted fields so missing values don't keep stale data
        _reset_extracted_fields(invoice)

        # Save parsing diffs
        for diff in diffs:
            parsing_diff = ParsingDiff(
                invoice_id=invoice_id,
                field_name=diff['field_name'],
                ocr_value=diff['ocr_value'],
                llm_value=diff['llm_value'],
                final_value=diff['final_value'],
                source=diff['source'],
                resolved=0 if diff['needs_review'] else 1,
            )
            db.add(parsing_diff)

        # Update invoice with final data
        _update_invoice_from_fields(invoice, final_fields)

        # Extract normalized field bounding boxes for spatial proofreading.
        if invoice.file_type == 'pdf' and invoice.file_data:
            try:
                bboxes = await loop.run_in_executor(
                    _ocr_executor,
                    extract_pdf_field_bboxes,
                    invoice.file_data,
                    final_fields,
                )
                if bboxes:
                    invoice.field_bboxes = bboxes
            except Exception as bbox_err:
                logger.debug(f"Skipping PDF bbox extraction for invoice {invoice_id}: {bbox_err}")
        elif invoice.file_data:
            try:
                with Image.open(BytesIO(invoice.file_data)) as image:
                    image_size = image.size
                invoice.field_bboxes = _build_image_field_bboxes(
                    ocr_lines, final_fields, image_size
                )
            except Exception as bbox_err:
                logger.debug(f"Skipping image bbox extraction for invoice {invoice_id}: {bbox_err}")

        # Set status based on whether review is needed
        # Check for conflicts in diffs
        has_conflicts = any(d['needs_review'] for d in diffs)

        # Check for missing critical fields (these require review)
        critical_fields = [
            'invoice_number',
            'issue_date',
            'total_with_tax',
            'buyer_name',
            'buyer_tax_id',
            'seller_name',
            'seller_tax_id',
            'item_name',
        ]
        missing_fields = [f for f in critical_fields if not final_fields.get(f)]
        missing_critical = bool(missing_fields)
        if missing_critical:
            logger.warning(f"Invoice {invoice_id} missing critical fields: {missing_fields}")

        needs_review = has_conflicts or missing_critical
        if needs_review:
            invoice.status = InvoiceStatus.REVIEWING
        else:
            invoice.status = InvoiceStatus.CONFIRMED

        await db.commit()
        logger.info(f"Invoice {invoice_id} processed successfully (needs_review={needs_review})")
        return True

    except Exception as e:
        logger.error(f"Failed to process invoice {invoice_id}: {e}")
        await db.rollback()
        return False


def _update_invoice_from_fields(invoice: Invoice, fields: dict) -> None:
    """Update invoice fields from extracted data."""
    from datetime import datetime
    from decimal import Decimal

    if fields.get('invoice_number'):
        invoice.invoice_number = fields['invoice_number']

    if fields.get('issue_date'):
        try:
            invoice.issue_date = datetime.strptime(fields['issue_date'], '%Y-%m-%d').date()
        except ValueError:
            pass

    if fields.get('buyer_name'):
        invoice.buyer_name = fields['buyer_name']

    if fields.get('buyer_tax_id'):
        invoice.buyer_tax_id = fields['buyer_tax_id']

    if fields.get('seller_name'):
        invoice.seller_name = fields['seller_name']

    if fields.get('seller_tax_id'):
        invoice.seller_tax_id = fields['seller_tax_id']

    if fields.get('item_name'):
        invoice.item_name = fields['item_name']

    if fields.get('total_with_tax'):
        try:
            invoice.total_with_tax = Decimal(fields['total_with_tax'])
        except (ValueError, TypeError):
            pass

    if fields.get('amount'):
        try:
            invoice.amount = Decimal(fields['amount'])
        except (ValueError, TypeError):
            pass

    if fields.get('tax_amount'):
        try:
            invoice.tax_amount = Decimal(fields['tax_amount'])
        except (ValueError, TypeError):
            pass

    if fields.get('tax_rate'):
        invoice.tax_rate = fields['tax_rate']


def check_llm_available() -> bool:
    """Check if LLM service is available."""
    return get_llm_service().is_available
