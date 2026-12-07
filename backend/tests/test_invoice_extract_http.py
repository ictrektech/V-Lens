"""HTTP contract for stateless invoice recognition."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import current_user
from app.routers import invoices
from app.services import invoice_service


def client(monkeypatch, extractor):
    monkeypatch.setattr(invoice_service, "extract_invoice_local", extractor)
    app = FastAPI()
    app.state.limiter = invoices.limiter
    app.include_router(invoices.router, prefix="/api/invoices")
    app.dependency_overrides[current_user] = lambda: "fixture-user"
    return TestClient(app)


def payload():
    return {
        "invoice": {
            "invoice_number": "26442000000123456789",
            "invoice_code": "044001900111",
            "invoice_type": "普通发票",
            "issue_date": "2026-12-01",
            "buyer_name": "北京甲公司",
            "buyer_tax_id": "91110101MA01ABCD1X",
            "seller_name": "中国电信",
            "seller_tax_id": "91440300MA02EFGH2Y",
            "item_name": "*信息技术服务*宽带充值",
            "amount": "102.76",
            "tax_rate": "6%",
            "tax_amount": "6.17",
            "total_with_tax": "108.93",
            "is_red": False,
            "page_count": 1,
        },
        "confidence": 0.96,
        "confidence_percent": 96.0,
        "missing_fields": [],
        "meta": {"engine": "paddleocr-vl", "elapsed_ms": 1200},
    }


def test_returns_the_typed_contract(monkeypatch):
    async def fake(_content, _file_type, token=None, model=None):
        assert token == "fixture-vos"
        assert model == "auto"
        return payload()

    api = client(monkeypatch, fake)
    response = api.post(
        "/api/invoices/extract",
        headers={"authorization": "Bearer fixture-vos"},
        files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["invoice"]["invoice_code"] == "044001900111"
    assert body["invoice"]["page_count"] == 1
    assert body["missing_fields"] == []
    assert body["meta"]["engine"] == "paddleocr-vl"


def test_rejects_unsupported_type(monkeypatch):
    async def fake(_content, _file_type, _token=None):
        return payload()

    api = client(monkeypatch, fake)
    response = api.post("/api/invoices/extract", files={"file": ("a.txt", b"x", "text/plain")})
    assert response.status_code == 415


def test_rejects_empty_file(monkeypatch):
    async def fake(_content, _file_type, _token=None):
        return payload()

    api = client(monkeypatch, fake)
    response = api.post(
        "/api/invoices/extract",
        files={"file": ("a.pdf", b"", "application/pdf")},
    )
    assert response.status_code == 400


def test_rejects_oversized_file(monkeypatch):
    async def fake(_content, _file_type, _token=None):
        return payload()

    api = client(monkeypatch, fake)
    monkeypatch.setattr(invoices.settings, "max_file_size", 16, raising=False)
    response = api.post(
        "/api/invoices/extract",
        files={"file": ("a.pdf", b"x" * 64, "application/pdf")},
    )
    assert response.status_code == 413


def test_failure_hides_internal_details(monkeypatch):
    async def fake(_content, _file_type, _token=None):
        raise RuntimeError("dial http://10.0.0.5:11434 model=secret-model failed")

    api = client(monkeypatch, fake)
    response = api.post(
        "/api/invoices/extract",
        files={"file": ("a.jpg", b"img", "image/jpeg")},
    )
    assert response.status_code == 503
    hidden = "secret-model" not in response.text and "11434" not in response.text
    assert hidden
