"""HTTP tests for POST /api/documents/extract."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import current_user
from app.rate_limit import limiter
from app.routers import documents
from app.services.document_polish_service import PolishResult, PolishUnavailableError
from _pdf_factory import make_table_pdf


@pytest.fixture()
def client():
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(documents.router, prefix="/api/documents")
    app.dependency_overrides[current_user] = lambda: "test-user"
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_extract_pdf_returns_requested_projections(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("report.pdf", make_table_pdf(), "application/pdf")},
        data={"outputs": "text,tables,layout"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["page_count"] == 1
    assert payload["meta"]["engine"] == "pdfplumber"
    assert "Annual Report 2026" in payload["text"]
    assert len(payload["tables"]) == 1
    assert payload["tables"][0]["n_rows"] == 3
    assert payload["pages"][0]["blocks"]


def test_rejects_unsupported_extension(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 400
    assert "不支持的文件类型" in response.json()["detail"]


def test_rejects_unknown_output(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("report.pdf", make_table_pdf(), "application/pdf")},
        data={"outputs": "text,unknown"},
    )
    assert response.status_code == 400
    assert "不支持的输出类型" in response.json()["detail"]


def test_rejects_empty_file(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("report.pdf", b"", "application/pdf")},
    )
    assert response.status_code == 400
    assert "文件内容为空" in response.json()["detail"]


def test_fields_are_deferred_to_the_llm_layer(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("report.pdf", make_table_pdf(), "application/pdf")},
        data={"outputs": "fields"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["fields"] == {}
    assert any("字段抽取" in warning for warning in payload["meta"]["warnings"])


def test_invalid_pdf_returns_parse_error(client):
    response = client.post(
        "/api/documents/extract",
        files={"file": ("broken.pdf", b"not a pdf", "application/pdf")},
    )
    assert response.status_code == 422
    assert "解析失败" in response.json()["detail"]


def test_extract_pins_selected_ocr_model(client, monkeypatch):
    from app.schemas.document import DocumentMeta, DocumentResult

    calls = {}

    def _fake_extract(content, filename, extension, outputs, ocr_model):
        calls["ocr_model"] = ocr_model
        return DocumentResult(
            document_id="doc-1",
            text="hello",
            tables=[],
            fields=None,
            pages=[],
            meta=DocumentMeta(
                filename=filename,
                content_type="image/png",
                size_bytes=len(content),
                page_count=1,
                engine="ocr",
                bbox_unit="normalized",
                elapsed_ms=1,
                outputs=list(outputs),
                warnings=[],
            ),
        )

    monkeypatch.setattr(documents, "extract_document", _fake_extract)
    monkeypatch.setattr(
        documents.ocr_local,
        "local_models",
        lambda settings=None: [
            documents.ocr_local.LocalModel(
                model_id="deepseek-ocr",
                name="DeepSeek-OCR 3B",
                role="precise",
                capabilities=frozenset({"printed"}),
                vram_gb=3.0,
                scheduler_model="manual/deepseek-ocr:3b",
                ready=True,
                hot=False,
                source="local",
            )
        ],
    )

    response = client.post(
        "/api/documents/extract",
        files={"file": ("page.png", b"fake-png", "image/png")},
        data={"outputs": "text", "model": "deepseek-ocr"},
    )

    assert response.status_code == 200
    assert calls["ocr_model"] == "manual/deepseek-ocr:3b"


def test_extract_rejects_unready_ocr_model(client, monkeypatch):
    monkeypatch.setattr(documents.ocr_local, "local_models", lambda settings=None: [])

    response = client.post(
        "/api/documents/extract",
        files={"file": ("page.png", b"fake-png", "image/png")},
        data={"model": "missing-model"},
    )

    assert response.status_code == 400
    assert "未在本机就绪" in response.json()["detail"]


def test_preview_pdf_page(client):
    response = client.post(
        "/api/documents/preview",
        files={"file": ("report.pdf", make_table_pdf(), "application/pdf")},
        data={"page": "1", "dpi": "100"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")


def test_polish_text_endpoint(client, monkeypatch):
    def _fake_polish(text, mode, access_token):
        assert mode == "clean"
        assert access_token is None
        return PolishResult(
            text="校对后的文本 12500.00 元",
            changed=True,
            provider="v_scheduler",
            model="auto",
            chunks=1,
            warnings=[],
            elapsed_ms=12,
        )

    monkeypatch.setattr(documents, "polish_text", _fake_polish)

    response = client.post(
        "/api/documents/polish",
        json={"text": "校对后的文本 12500.00 元", "mode": "clean"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["text"] == "校对后的文本 12500.00 元"
    assert payload["provider"] == "v_scheduler"
    assert payload["changed"] is True


def test_polish_text_returns_503_when_provider_missing(client, monkeypatch):
    def _unavailable(text, mode, access_token):
        raise PolishUnavailableError("未配置可用的大模型")

    monkeypatch.setattr(documents, "polish_text", _unavailable)

    response = client.post(
        "/api/documents/polish",
        json={"text": "一段文本"},
    )

    assert response.status_code == 503
    assert "大模型" in response.json()["detail"]
