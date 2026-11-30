"""Tenant isolation contracts for the VOS multi-user deployment.

Every invoice and reimbursement set carries a ``user_id`` taken from the VOS
identity resolved in ``app.auth``. These tests pin the invariant that a caller
can never read, mutate, export or delete another tenant's data by guessing ids.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.config as config_module
from app.auth import current_user
from app.config import Settings
from app.services.vos_token import reset_vos_token, set_vos_token
from app.database import Base, get_db
from app.models.invoice import Invoice, InvoiceStatus
from app.rate_limit import limiter
from app.routers import invoices as invoices_router
from app.routers import reimbursement_sets as sets_router
from app.routers import settings as settings_router


class _SyncToAsyncSession:
    """Minimal async facade over a sync Session, mirroring the existing test fixtures."""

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
    app.include_router(sets_router.router, prefix="/api/reimbursement-sets")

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


def _seed_invoice(SessionLocal, user_id: str, number: str) -> int:
    with SessionLocal() as db:
        invoice = Invoice(
            file_name=f"{user_id}.pdf",
            file_type="pdf",
            file_data=b"%PDF-1.4 tenant fixture",
            invoice_number=number,
            issue_date=date(2026, 11, 24),
            buyer_name="星云数科（上海）有限公司",
            seller_name="云杉网络技术（杭州）有限公司",
            item_name="*信息技术服务*对象存储服务费",
            amount=Decimal("100.00"),
            tax_amount=Decimal("6.00"),
            total_with_tax=Decimal("106.00"),
            status=InvoiceStatus.REVIEWING,
            owner="周明远",
            user_id=user_id,
        )
        db.add(invoice)
        db.commit()
        db.refresh(invoice)
        return invoice.id


def test_invoice_routes_are_tenant_scoped(env):
    client, SessionLocal, actor = env
    alice_invoice = _seed_invoice(SessionLocal, "alice", "26310000000000000001")

    actor["user"] = "bob"
    listing = client.get("/api/invoices").json()
    assert listing["total"] == 0
    assert listing["items"] == []

    assert client.get(f"/api/invoices/{alice_invoice}").status_code == 404
    assert client.get(f"/api/invoices/{alice_invoice}/file").status_code == 404
    assert client.delete(f"/api/invoices/{alice_invoice}").status_code == 404
    assert client.post(f"/api/invoices/{alice_invoice}/confirm").status_code == 404

    stats = client.get("/api/invoices/statistics").json()
    assert stats["count"] == 0
    assert stats["total_count"] == 0
    assert stats["global_counts"]["all"] == 0

    actor["user"] = "alice"
    assert client.get(f"/api/invoices/{alice_invoice}").status_code == 200
    assert client.get(f"/api/invoices/{alice_invoice}/file").status_code == 200
    assert client.get("/api/invoices").json()["total"] == 1


def test_duplicate_detection_does_not_leak_across_tenants(env):
    client, SessionLocal, actor = env
    _seed_invoice(SessionLocal, "alice", "26310000000000000002")

    actor["user"] = "bob"
    _seed_invoice(SessionLocal, "bob", "26310000000000000002")

    # Same invoice number on both tenants must not produce a cross-tenant warning.
    items = client.get("/api/invoices").json()["items"]
    assert len(items) == 1
    assert items[0]["duplicate_warning"] is None

    actor["user"] = "alice"
    items = client.get("/api/invoices").json()["items"]
    assert len(items) == 1
    assert items[0]["duplicate_warning"] is None


def test_reimbursement_sets_are_tenant_scoped(env):
    client, SessionLocal, actor = env
    alice_invoice = _seed_invoice(SessionLocal, "alice", "26310000000000000003")

    actor["user"] = "alice"
    created = client.post(
        "/api/reimbursement-sets",
        json={"name": "Alice 差旅", "invoice_ids": [alice_invoice]},
    )
    assert created.status_code == 201
    alice_set = created.json()["id"]

    actor["user"] = "bob"
    assert client.get("/api/reimbursement-sets").json() == []
    assert client.get(f"/api/reimbursement-sets/{alice_set}").status_code == 404
    assert client.patch(
        f"/api/reimbursement-sets/{alice_set}", json={"name": "hijack"}
    ).status_code == 404
    assert client.delete(f"/api/reimbursement-sets/{alice_set}").status_code == 404

    bob_set = client.post("/api/reimbursement-sets", json={"name": "Bob 差旅"}).json()["id"]
    hijack = client.post(
        f"/api/reimbursement-sets/{bob_set}/items",
        json={"invoice_ids": [alice_invoice]},
    )
    assert hijack.status_code == 404

    actor["user"] = "alice"
    assert len(client.get("/api/reimbursement-sets").json()) == 1


def test_demo_seed_is_per_tenant(env):
    client, SessionLocal, actor = env

    actor["user"] = "alice"
    alice_seed = client.post("/api/invoices/demo-seed").json()
    assert alice_seed["seeded"] is True
    assert alice_seed["count"] == 5

    actor["user"] = "bob"
    bob_seed = client.post("/api/invoices/demo-seed").json()
    assert bob_seed["seeded"] is True
    assert bob_seed["count"] == 5

    actor["user"] = "alice"
    alice_items = client.get("/api/invoices").json()["items"]
    assert {item["id"] for item in alice_items} == set(alice_seed["invoice_ids"])

    actor["user"] = "bob"
    bob_items = client.get("/api/invoices").json()["items"]
    assert {item["id"] for item in bob_items} == set(bob_seed["invoice_ids"])
    assert set(alice_seed["invoice_ids"]).isdisjoint(bob_seed["invoice_ids"])


def test_legacy_rows_without_tenant_belong_to_local(env):
    client, SessionLocal, actor = env
    legacy_id = _seed_invoice(SessionLocal, None, "26310000000000000004")

    actor["user"] = "alice"
    assert client.get(f"/api/invoices/{legacy_id}").status_code == 404

    actor["user"] = "local"
    assert client.get(f"/api/invoices/{legacy_id}").status_code == 200


def test_v_scheduler_uses_the_callers_vos_token():
    settings = Settings(_env_file=None, vos_mode=True, v_scheduler_model="auto")
    handle = set_vos_token("vos-user-token")
    try:
        api_key, model, base_url = settings.get_provider_credentials("v_scheduler")
        assert api_key == "vos-user-token"
        assert model == "auto"
        assert base_url == settings.v_scheduler_base_url
        assert settings.is_provider_configured("v_scheduler") is True
        assert settings.get_active_llm_provider() == "v_scheduler"
    finally:
        reset_vos_token(handle)


def test_v_scheduler_is_inactive_outside_vos():
    settings = Settings(_env_file=None, vos_mode=False)
    assert settings.is_provider_configured("v_scheduler") is False
    assert settings.get_active_llm_provider() != "v_scheduler"


def _settings_client():
    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/settings")
    return TestClient(app)


def test_v_scheduler_models_endpoint_is_local_mode_safe(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    monkeypatch.delenv("VOS_MODE", raising=False)
    config_module.clear_settings_cache()
    try:
        response = _settings_client().get("/api/settings/v-scheduler/models")
        assert response.status_code == 200
        body = response.json()
        assert body["available"] is False
        assert body["models"] == []
    finally:
        config_module.clear_settings_cache()


def test_v_scheduler_models_uses_caller_token_and_flags_ocr(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    monkeypatch.setenv("VOS_MODE", "true")
    config_module.clear_settings_cache()

    captured_headers: dict[str, str] = {}

    class _FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "data": [
                    {"id": "ml-server/PP-OCRv5_server", "name": "PP-OCRv5 Server"},
                    {"id": "Qwen/Qwen2.5-VL-72B-Instruct", "name": "Qwen2.5 VL 72B"},
                ]
            }

    async def _fake_get(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        return _FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    try:
        response = _settings_client().get(
            "/api/settings/v-scheduler/models",
            headers={"Authorization": "Bearer vos-user-token"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["available"] is True
        assert captured_headers["Authorization"] == "Bearer vos-user-token"
        ocr_models = [m for m in body["models"] if m["ocr"]]
        assert [m["id"] for m in ocr_models] == ["ml-server/PP-OCRv5_server"]
        assert any(m["vision"] and not m["ocr"] for m in body["models"])
    finally:
        config_module.clear_settings_cache()


def test_v_scheduler_configure_persists_model_without_api_key(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    monkeypatch.setenv("VOS_MODE", "true")
    config_module.clear_settings_cache()
    try:
        response = _settings_client().post(
            "/api/settings/llm/configure",
            json={
                "provider": "v_scheduler",
                "api_key": "",
                "model": "ml-server/PP-OCRv5_server",
                "supports_vision": True,
            },
        )
        assert response.status_code == 200
        content = env_file.read_text(encoding="utf-8")
        assert "LLM_PROVIDER=v_scheduler" in content
        assert "V_SCHEDULER_MODEL=ml-server/PP-OCRv5_server" in content
    finally:
        config_module.clear_settings_cache()
