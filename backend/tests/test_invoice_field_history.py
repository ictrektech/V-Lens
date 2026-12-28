"""Contract tests for invoice field proofreading history, undo and restore-original.

Business invariants:
- Every actual field change while proofreading is recorded with old/new values.
- Undo restores the previous value of the latest revision for a field; stale
  revisions (a newer change exists) are rejected instead of silently clobbering.
- Restore-original returns recognized fields to the stored OCR result (LLM only
  as a fallback) without wiping manual reimbursement adjustments or owner.
- History is tenant-scoped: another tenant can neither read nor mutate it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import current_user
from app.database import Base, get_db
from app.models.invoice import (
    Invoice,
    InvoiceFieldHistory,
    InvoiceStatus,
    LlmResult,
    OcrResult,
    ParsingDiff,
)
from app.rate_limit import limiter
from app.routers import invoices as invoices_router


class _SyncToAsyncSession:
    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    def add(self, instance: Any) -> None:
        self._sync.add(instance)

    def get_bind(self):
        return self._sync.get_bind()

    async def execute(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.execute(statement, *args, **kwargs)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.scalar(statement, *args, **kwargs)

    async def flush(self) -> None:
        self._sync.flush()

    async def commit(self) -> None:
        self._sync.commit()

    async def rollback(self) -> None:
        self._sync.rollback()

    async def refresh(self, instance: Any) -> None:
        self._sync.refresh(instance)

    async def delete(self, instance: Any) -> None:
        self._sync.delete(instance)

    async def close(self) -> None:
        self._sync.close()


@pytest.fixture()
def env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(invoices_router.router, prefix="/api/invoices")

    actor = {"user": "alice"}

    async def _override_get_db():
        adapter = _SyncToAsyncSession(SessionLocal())
        try:
            yield adapter
        finally:
            await adapter.close()

    async def _override_user() -> str:
        return actor["user"]

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[current_user] = _override_user

    client = TestClient(app)
    yield client, SessionLocal, actor
    engine.dispose()


def _seed_invoice(SessionLocal, user_id: str = "alice") -> int:
    with SessionLocal() as db:
        invoice = Invoice(
            user_id=user_id,
            file_name="proofread.pdf",
            file_type="pdf",
            file_data=b"%PDF-1.4 history fixture",
            invoice_number="26310000008800000101",
            issue_date=date(2026, 11, 24),
            buyer_name="星云数科（上海）有限公司",
            buyer_tax_id="91310115MA1K4B238X",
            seller_name="云杉网络技术（杭州）有限公司",
            seller_tax_id="91330106MA2H9C512K",
            item_name="*信息技术服务*对象存储服务费",
            specification="标准企业版",
            unit="套",
            quantity=Decimal("1"),
            unit_price=Decimal("3207.55"),
            amount=Decimal("3207.55"),
            tax_rate="6%",
            tax_amount=Decimal("192.45"),
            total_with_tax=Decimal("3400.00"),
            status=InvoiceStatus.REVIEWING,
            owner="周明远",
        )
        db.add(invoice)
        db.commit()
        return invoice.id


def test_patch_records_history_and_skips_noop_or_status_only_changes(env):
    client, SessionLocal, _actor = env
    invoice_id = _seed_invoice(SessionLocal)

    detail = client.get(f"/api/invoices/{invoice_id}")
    assert detail.status_code == 200
    assert detail.json()["field_history"] == []

    r = client.patch(
        f"/api/invoices/{invoice_id}",
        json={
            "buyer_name": "星云数字科技（上海）有限公司",
            "total_with_tax": "3500.00",
            "status": InvoiceStatus.CONFIRMED.value,
        },
    )
    assert r.status_code == 200

    history = client.get(f"/api/invoices/{invoice_id}/history")
    assert history.status_code == 200
    items = history.json()
    assert len(items) == 2
    by_field = {item["field_name"]: item for item in items}
    assert by_field["buyer_name"]["old_value"] == "星云数科（上海）有限公司"
    assert by_field["buyer_name"]["new_value"] == "星云数字科技（上海）有限公司"
    assert by_field["buyer_name"]["source"] == "manual"
    assert by_field["buyer_name"]["can_undo"] is True
    assert by_field["total_with_tax"]["old_value"] == "3400.00"
    assert by_field["total_with_tax"]["new_value"] == "3500.00"
    assert "status" not in by_field

    # Re-saving the same value (even numerically equivalent) records nothing.
    same = client.patch(
        f"/api/invoices/{invoice_id}",
        json={"total_with_tax": "3500", "buyer_name": "星云数字科技（上海）有限公司"},
    )
    assert same.status_code == 200
    assert len(client.get(f"/api/invoices/{invoice_id}/history").json()) == 2

    detail = client.get(f"/api/invoices/{invoice_id}").json()
    assert len(detail["field_history"]) == 2
    assert all(item["can_undo"] for item in detail["field_history"])


def test_undo_restores_latest_and_rejects_stale_revisions(env):
    client, SessionLocal, _actor = env
    invoice_id = _seed_invoice(SessionLocal)

    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"total_with_tax": "3500.00"}).status_code
        == 200
    )
    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"total_with_tax": "3600.00"}).status_code
        == 200
    )
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert len(items) == 2
    older = items[1]
    latest = items[0]
    assert older["new_value"] == "3500.00"
    assert latest["new_value"] == "3600.00"
    assert latest["can_undo"] is True
    assert older["can_undo"] is False

    # Cannot skip over a newer revision of the same field via the explicit record endpoint.
    stale = client.post(f"/api/invoices/{invoice_id}/history/{older['id']}/undo")
    assert stale.status_code == 409
    assert Decimal(str(client.get(f"/api/invoices/{invoice_id}").json()["total_with_tax"])) == Decimal("3600.00")

    # One-click global undo steps back through the whole invoice's edits in order.
    undo = client.post(f"/api/invoices/{invoice_id}/undo")
    assert undo.status_code == 200
    body = undo.json()
    assert body["field_name"] == "total_with_tax"
    assert body["field_value"] == "3500.00"
    assert Decimal(str(client.get(f"/api/invoices/{invoice_id}").json()["total_with_tax"])) == Decimal("3500.00")

    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert len(items) == 3
    assert items[0]["source"] == "undo"
    assert items[0]["old_value"] == "3600.00"
    assert items[0]["new_value"] == "3500.00"
    assert items[0]["can_undo"] is False
    assert items[1]["reverted"] is True and items[1]["can_undo"] is False
    assert items[2]["reverted"] is False and items[2]["can_undo"] is True

    second = client.post(f"/api/invoices/{invoice_id}/undo")
    assert second.status_code == 200
    assert Decimal(str(client.get(f"/api/invoices/{invoice_id}").json()["total_with_tax"])) == Decimal("3400.00")
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert len(items) == 4
    assert items[0]["source"] == "undo" and items[0]["new_value"] == "3400.00"
    assert items[3]["reverted"] is True

    # Undoing past the beginning is rejected rather than reopening an old revision.
    exhausted = client.post(f"/api/invoices/{invoice_id}/undo")
    assert exhausted.status_code == 400
    assert "没有可撤销" in exhausted.json()["detail"]
    reverted = client.post(f"/api/invoices/{invoice_id}/history/{older['id']}/undo")
    assert reverted.status_code == 409

    # New edits after undo start a fresh undoable revision on top of the current value.
    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"total_with_tax": "3700.00"}).status_code
        == 200
    )
    assert client.post(f"/api/invoices/{invoice_id}/undo").status_code == 200
    assert Decimal(str(client.get(f"/api/invoices/{invoice_id}").json()["total_with_tax"])) == Decimal("3400.00")
    assert client.post(f"/api/invoices/{invoice_id}/undo").status_code == 400


def test_undo_cleared_field_restores_value_and_resolve_diff_records_history(env):
    client, SessionLocal, _actor = env
    invoice_id = _seed_invoice(SessionLocal)
    with SessionLocal() as db:
        diff = ParsingDiff(
            invoice_id=invoice_id,
            field_name="buyer_tax_id",
            ocr_value="91310115MA1K4B23SX",
            llm_value="91310115MA1K4B238X",
            final_value="91310115MA1K4B23SX",
            source="ocr",
            resolved=0,
        )
        db.add(diff)
        db.commit()
        diff_id = diff.id

    resolved = client.post(
        f"/api/invoices/{invoice_id}/diffs/{diff_id}/resolve",
        json={"source": "custom", "custom_value": "91310115MA1K4B23XX"},
    )
    assert resolved.status_code == 200
    assert client.get(f"/api/invoices/{invoice_id}").json()["buyer_tax_id"] == "91310115MA1K4B23XX"

    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert len(items) == 1
    assert items[0]["field_name"] == "buyer_tax_id"
    assert items[0]["old_value"] == "91310115MA1K4B238X"
    assert items[0]["new_value"] == "91310115MA1K4B23XX"
    assert items[0]["source"] == "manual"

    # Clearing a field is also recorded, and undo restores the previous value.
    cleared = client.patch(f"/api/invoices/{invoice_id}", json={"buyer_tax_id": None})
    assert cleared.status_code == 200
    assert client.get(f"/api/invoices/{invoice_id}").json()["buyer_tax_id"] is None
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert items[0]["old_value"] == "91310115MA1K4B23XX"
    assert items[0]["new_value"] is None

    undo = client.post(f"/api/invoices/{invoice_id}/undo")
    assert undo.status_code == 200
    assert client.get(f"/api/invoices/{invoice_id}").json()["buyer_tax_id"] == "91310115MA1K4B23XX"


def test_restore_original_recognition_restores_ocr_fields_and_keeps_manual_adjustments(env):
    client, SessionLocal, _actor = env
    invoice_id = _seed_invoice(SessionLocal)
    with SessionLocal() as db:
        db.add(
            OcrResult(
                invoice_id=invoice_id,
                invoice_number="26310000008800000101",
                issue_date="2026-11-24",
                buyer_name="星云数科（上海）有限公司",
                buyer_tax_id=None,
                seller_name="云杉网络技术（杭州）有限公司",
                seller_tax_id="91330106MA2H9C512K",
                item_name="*信息技术服务*对象存储服务费",
                total_with_tax="3400.00",
                amount="3207.55",
                tax_amount="192.45",
                tax_rate="6%",
                specification="标准企业版",
                unit="套",
                quantity="1",
                unit_price="3207.55",
            )
        )
        db.commit()

    # User proofreads several fields plus reimbursement adjustments.
    patch = client.patch(
        f"/api/invoices/{invoice_id}",
        json={
            "buyer_name": "错误抬头公司",
            "buyer_tax_id": "91310115MA1K4B23XX",
            "total_with_tax": "3500.00",
            "quantity": "2",
            "reimbursable_amount": "3000.00",
            "reimbursement_note": "差旅超标核减",
            "owner": "林澈",
        },
    )
    assert patch.status_code == 200

    restore = client.post(f"/api/invoices/{invoice_id}/restore-original")
    assert restore.status_code == 200
    body = restore.json()
    changed = set(body["changed_fields"])
    assert {"buyer_name", "buyer_tax_id", "total_with_tax", "quantity"} <= changed
    assert body["changed_count"] == len(body["changed_fields"])

    detail = client.get(f"/api/invoices/{invoice_id}").json()
    assert detail["buyer_name"] == "星云数科（上海）有限公司"
    assert detail["buyer_tax_id"] is None  # original recognition had no tax id
    assert Decimal(str(detail["total_with_tax"])) == Decimal("3400.00")
    assert Decimal(str(detail["quantity"])) == Decimal("1")
    assert detail["issue_date"] == "2026-11-24"
    # Manual reimbursement adjustments and owner are not recognition fields.
    assert Decimal(str(detail["reimbursable_amount"])) == Decimal("3000.00")
    assert detail["reimbursement_note"] == "差旅超标核减"
    assert detail["owner"] == "林澈"

    history = client.get(f"/api/invoices/{invoice_id}/history").json()
    restore_entries = [item for item in history if item["source"] == "restore"]
    assert {item["field_name"] for item in restore_entries} == {
        "buyer_name",
        "buyer_tax_id",
        "total_with_tax",
        "quantity",
    }
    by_field = {item["field_name"]: item for item in restore_entries}
    assert by_field["buyer_name"]["old_value"] == "错误抬头公司"
    assert by_field["buyer_name"]["new_value"] == "星云数科（上海）有限公司"
    assert by_field["buyer_tax_id"]["new_value"] is None
    # Restore resets the proofreading baseline: previous edits are reverted and
    # restore rows themselves are not individually undoable.
    assert all(item["reverted"] for item in history if item["source"] == "manual")
    assert all(not item["can_undo"] for item in restore_entries)
    exhausted = client.post(f"/api/invoices/{invoice_id}/undo")
    assert exhausted.status_code == 400

    # Restoring again is a no-op with no extra history rows.
    again = client.post(f"/api/invoices/{invoice_id}/restore-original")
    assert again.status_code == 200
    assert again.json()["changed_count"] == 0
    assert len(client.get(f"/api/invoices/{invoice_id}").json()["field_history"]) == len(history)


def test_restore_falls_back_to_llm_and_rejects_when_no_recognition(env):
    client, SessionLocal, _actor = env
    invoice_id = _seed_invoice(SessionLocal)
    no_recognition = client.post(f"/api/invoices/{invoice_id}/restore-original")
    assert no_recognition.status_code == 400
    assert "原始识别结果" in no_recognition.json()["detail"]

    with SessionLocal() as db:
        db.add(
            LlmResult(
                invoice_id=invoice_id,
                invoice_number="26310000008800000101",
                buyer_name="LLM 识别抬头",
                total_with_tax="3400.00",
                item_name="*信息技术服务*对象存储服务费",
            )
        )
        db.commit()

    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"buyer_name": "手改抬头"}).status_code
        == 200
    )
    restore = client.post(f"/api/invoices/{invoice_id}/restore-original")
    assert restore.status_code == 200
    detail = client.get(f"/api/invoices/{invoice_id}").json()
    assert detail["buyer_name"] == "LLM 识别抬头"
    assert any(item["source"] == "restore" for item in detail["field_history"])


def test_history_is_tenant_scoped(env):
    client, SessionLocal, actor = env
    invoice_id = _seed_invoice(SessionLocal, user_id="alice")
    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"buyer_name": "Alice 修改"}).status_code
        == 200
    )
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    history_id = items[0]["id"]

    actor["user"] = "bob"
    assert client.get(f"/api/invoices/{invoice_id}/history").status_code == 404
    assert client.post(f"/api/invoices/{invoice_id}/history/{history_id}/undo").status_code == 404
    assert client.post(f"/api/invoices/{invoice_id}/restore-original").status_code == 404
    assert client.post(f"/api/invoices/{invoice_id}/undo").status_code == 404
    assert client.get(f"/api/invoices/{invoice_id}").status_code == 404
    # Bob cannot undo Alice's invoice even when posting to a history id he guesses.
    assert client.post(f"/api/invoices/{invoice_id}/history/{history_id}/undo").status_code == 404

    actor["user"] = "alice"
    assert client.get(f"/api/invoices/{invoice_id}").json()["buyer_name"] == "Alice 修改"
    with SessionLocal() as db:
        entries = db.query(InvoiceFieldHistory).filter_by(invoice_id=invoice_id).all()
        assert len(entries) == 1


def test_delete_history_only_soft_deletes_inactive_records_without_touching_invoice(env):
    client, SessionLocal, actor = env
    invoice_id = _seed_invoice(SessionLocal)
    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"total_with_tax": "3500.00"}).status_code
        == 200
    )
    assert (
        client.patch(f"/api/invoices/{invoice_id}", json={"total_with_tax": "3600.00"}).status_code
        == 200
    )
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    assert all(item["deletable"] is False for item in items)
    active_ids = [item["id"] for item in items]

    # Active proofreading revisions cannot be deleted (newest or older).
    blocked = client.post(
        f"/api/invoices/{invoice_id}/history/delete",
        json={"history_ids": active_ids},
    )
    assert blocked.status_code == 409
    assert "不可删除" in blocked.json()["detail"]
    assert len(client.get(f"/api/invoices/{invoice_id}/history").json()) == 2

    # Undo both steps so revisions become inactive and deletable.
    assert client.post(f"/api/invoices/{invoice_id}/undo").status_code == 200
    assert client.post(f"/api/invoices/{invoice_id}/undo").status_code == 200
    items = client.get(f"/api/invoices/{invoice_id}/history").json()
    reverted = [item for item in items if item["reverted"]]
    assert len(reverted) == 2
    assert all(item["deletable"] is True for item in reverted)

    r = client.post(
        f"/api/invoices/{invoice_id}/history/delete",
        json={"history_ids": [reverted[0]["id"]]},
    )
    assert r.status_code == 200
    assert r.json()["deleted_count"] == 1
    after = client.get(f"/api/invoices/{invoice_id}").json()
    assert after["total_with_tax"] == "3400.00"
    assert reverted[0]["id"] not in {item["id"] for item in after["field_history"]}

    # Another tenant cannot delete Alice's history.
    actor["user"] = "bob"
    other = client.post(
        f"/api/invoices/{invoice_id}/history/delete",
        json={"history_ids": [reverted[1]["id"]]},
    )
    assert other.status_code == 404
