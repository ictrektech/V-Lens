"""Invoice processing service."""

import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from typing import Dict, Any, List, Tuple, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

from PIL import Image
from app.models.invoice import Invoice, OcrResult, LlmResult, ParsingDiff, InvoiceStatus
from app.services.ocr_service import get_ocr_service, get_field_extractor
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


def _run_ocr(
    file_data: bytes, file_type: str, ocr_model: str | None = None
) -> Tuple[str, float, Dict[str, Any], List[Dict[str, Any]]]:
    """Run OCR processing in a separate thread.

    Args:
        file_data: Raw file bytes
        file_type: File type (pdf, jpg, png, etc.)
        ocr_model: Optional OCR model id pinning this parse to one worker node

    Returns:
        Tuple of (raw_text, confidence, extracted_fields, ocr_lines)
    """
    ocr_service = get_ocr_service()
    extractor = get_field_extractor()

    if file_type == 'pdf':
        raw_text, confidence, ocr_lines = ocr_service.process_pdf(file_data, ocr_model)
    else:
        raw_text, confidence, ocr_lines = ocr_service.process_image(file_data, ocr_model)

    ocr_fields = extractor.extract_fields(raw_text, ocr_lines)
    return raw_text, confidence, ocr_fields, ocr_lines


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


async def process_invoice(
    invoice_id: int,
    db: AsyncSession,
    user_id: str,
    access_token: Optional[str] = None,
    ocr_model: Optional[str] = None,
) -> bool:
    async with _processing_lock(invoice_id):
        return await _process_invoice(invoice_id, db, user_id, access_token, ocr_model)


async def _process_invoice(
    invoice_id: int,
    db: AsyncSession,
    user_id: str,
    access_token: Optional[str] = None,
    ocr_model: Optional[str] = None,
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

        # Run OCR and LLM vision in PARALLEL using separate thread pools
        loop = asyncio.get_running_loop()

        # Create tasks for parallel execution
        # OCR uses CPU-bound pool, LLM uses I/O-bound pool
        ocr_task = loop.run_in_executor(
            _ocr_executor, _run_ocr, invoice.file_data, invoice.file_type, ocr_model
        )
        llm_task = loop.run_in_executor(
            _llm_executor, _run_llm_vision, invoice.file_data, invoice.file_type, access_token
        )

        # Wait for both tasks to complete
        logger.info(f"Running OCR and LLM vision in parallel for invoice {invoice_id}")
        ocr_result_data, llm_fields = await asyncio.gather(ocr_task, llm_task)

        # Unpack OCR results
        raw_text, confidence, ocr_fields, ocr_lines = ocr_result_data
        has_llm = _has_meaningful_fields(llm_fields)

        logger.info(f"OCR completed: {len(ocr_fields)} fields extracted")
        logger.info(f"LLM vision completed: {len(llm_fields)} fields extracted (has_llm={has_llm})")

        # Save OCR result (record which OCR engine/node produced it)
        from app.services.ocr_service import effective_ocr_model

        used_ocr_model = ocr_model or effective_ocr_model(settings)
        ocr_result = OcrResult(
            invoice_id=invoice_id,
            raw_text=raw_text,
            model_id=used_ocr_model,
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
