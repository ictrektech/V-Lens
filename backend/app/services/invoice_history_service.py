"""Durable ledger for invoice field proofreading changes.

Every manual edit, diff resolution, undo and restore-original writes one row
per changed field with its previous and next value.  The ledger is the source
of truth for the proofreading history UI and for undoing a revision.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.invoice import InvoiceFieldHistory

HISTORY_FIELDS: tuple[str, ...] = (
    "invoice_number",
    "issue_date",
    "buyer_name",
    "buyer_tax_id",
    "seller_name",
    "seller_tax_id",
    "item_name",
    "total_with_tax",
    "specification",
    "unit",
    "quantity",
    "unit_price",
    "amount",
    "tax_rate",
    "tax_amount",
    "reimbursable_amount",
    "reimbursement_note",
    "owner",
)

# Fields produced by recognition.  Adjustments (reimbursable amount / note)
# and metadata (owner) are proofreading edits, not recognized values.
RECOGNITION_FIELDS: tuple[str, ...] = (
    "invoice_number",
    "issue_date",
    "buyer_name",
    "buyer_tax_id",
    "seller_name",
    "seller_tax_id",
    "item_name",
    "total_with_tax",
    "specification",
    "unit",
    "quantity",
    "unit_price",
    "amount",
    "tax_rate",
    "tax_amount",
)

NUMERIC_FIELDS: frozenset[str] = frozenset(
    {
        "total_with_tax",
        "quantity",
        "unit_price",
        "amount",
        "tax_amount",
        "reimbursable_amount",
    }
)

SOURCE_LABELS: dict[str, str] = {
    "manual": "手动修改",
    "ocr": "采纳本地 OCR",
    "llm": "采纳 AI 视觉",
    "undo": "撤销修改",
    "restore": "恢复原始识别",
}


def history_value(field_name: str, value) -> Optional[str]:
    """Normalize a typed ORM column value into the ledger's text representation."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    text = str(value).strip()
    return text or None


def values_equal(field_name: str, old_value: Optional[str], new_value: Optional[str]) -> bool:
    """Compare normalized history values, treating numeric equivalents as equal."""
    if old_value is None and new_value is None:
        return True
    if old_value is None or new_value is None:
        return False
    if field_name in NUMERIC_FIELDS:
        def _decimal(raw: str) -> Optional[Decimal]:
            cleaned = re.sub(r"[¥￥,\s]", "", raw).replace("－", "-").replace("−", "-")
            try:
                return Decimal(cleaned)
            except (InvalidOperation, ValueError):
                return None

        left, right = _decimal(old_value), _decimal(new_value)
        if left is not None and right is not None:
            return left == right
    return old_value == new_value


def coerce_invoice_value(field_name: str, raw_value):
    """Convert a ledger/recognition string back into the invoice column type."""
    if raw_value is None:
        return None
    if isinstance(raw_value, (date, datetime, Decimal)):
        if field_name == "issue_date" and isinstance(raw_value, datetime):
            return raw_value.date()
        return raw_value
    text = str(raw_value).strip()
    if not text:
        return None
    if field_name == "issue_date":
        normalized = (
            text.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-")
        )
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%m-%d-%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(normalized, fmt).date()
            except ValueError:
                continue
        return None
    if field_name in NUMERIC_FIELDS:
        cleaned = re.sub(r"[¥￥,\s]", "", text).replace("－", "-").replace("−", "-")
        try:
            return Decimal(cleaned)
        except (InvalidOperation, ValueError):
            return None
    return text


def append_history(
    db: AsyncSession,
    invoice_id: int,
    field_name: str,
    old_value,
    new_value,
    *,
    source: str,
    user_id: Optional[str] = None,
) -> Optional[InvoiceFieldHistory]:
    """Record one field change if the normalized values differ."""
    old_norm = history_value(field_name, old_value)
    new_norm = history_value(field_name, new_value)
    if values_equal(field_name, old_norm, new_norm):
        return None
    entry = InvoiceFieldHistory(
        invoice_id=invoice_id,
        field_name=field_name,
        old_value=old_norm,
        new_value=new_norm,
        source=source,
        user_id=user_id,
    )
    db.add(entry)
    return entry


def is_undoable_entry(entry: InvoiceFieldHistory) -> bool:
    """An entry is undoable when it is an active, visible proofreading revision."""
    return (
        not entry.reverted
        and not entry.deleted
        and entry.source not in ("undo", "restore")
    )


def mark_undoable(entries: list[InvoiceFieldHistory]) -> list[dict]:
    """Serialize history newest-first and mark the latest active revision per field."""
    seen_active_fields: set[str] = set()
    result: list[dict] = []
    for entry in entries:
        can_undo = (
            is_undoable_entry(entry)
            and entry.field_name not in seen_active_fields
            and not values_equal(entry.field_name, entry.old_value, entry.new_value)
        )
        if is_undoable_entry(entry):
            seen_active_fields.add(entry.field_name)
        result.append(
            {
                "id": entry.id,
                "invoice_id": entry.invoice_id,
                "field_name": entry.field_name,
                "old_value": entry.old_value,
                "new_value": entry.new_value,
                "source": entry.source,
                "reverted": bool(entry.reverted),
                "deletable": not is_undoable_entry(entry),
                "user_id": entry.user_id,
                "created_at": entry.created_at,
                "can_undo": can_undo,
            }
        )
    return result
