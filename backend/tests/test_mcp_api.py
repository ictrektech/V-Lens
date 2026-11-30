"""Protocol-level tests for the minimal MCP endpoint."""

from __future__ import annotations

import base64

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import current_user
from app.rate_limit import limiter
from app.routers import mcp as mcp_router
from app.services.document_polish_service import PolishResult
from _pdf_factory import make_table_pdf


@pytest.fixture()
def client():
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(mcp_router.router, prefix="/mcp")
    app.dependency_overrides[current_user] = lambda: "test-user"
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _rpc(client: TestClient, method: str, params: dict | None = None, request_id: int = 1):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
    )


def test_initialize_and_tools_list(client):
    response = _rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["result"]["protocolVersion"] == "2025-06-18"
    assert payload["result"]["serverInfo"]["name"] == "v-lens-documents"
    assert response.headers.get("Mcp-Session-Id")

    tools_response = _rpc(client, "tools/list")
    tools = tools_response.json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {"extract_document", "polish_text"}


def test_extract_document_tool(client):
    encoded = base64.b64encode(make_table_pdf()).decode("ascii")

    response = _rpc(
        client,
        "tools/call",
        {
            "name": "extract_document",
            "arguments": {
                "source_base64": encoded,
                "filename": "report.pdf",
                "outputs": ["text", "tables"],
                "include_pages": False,
            },
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    payload = result["structuredContent"]
    assert "Annual Report 2026" in payload["text"]
    assert len(payload["tables"]) == 1
    assert "pages" not in payload


def test_polish_text_tool_uses_vos_token(client, monkeypatch):
    def _fake_polish(text, mode, access_token):
        assert text == "合 同 编 号 12500.00"
        assert mode == "clean"
        assert access_token == "test-token"
        return PolishResult(
            text="合同编号 12500.00",
            changed=True,
            provider="v_scheduler",
            model="api.deepseek.com/deepseek-flash",
            chunks=1,
            warnings=[],
            elapsed_ms=20,
        )

    monkeypatch.setattr(mcp_router, "polish_text", _fake_polish)

    response = client.post(
        "/mcp",
        headers={"Authorization": "Bearer test-token"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "polish_text",
                "arguments": {"text": "合 同 编 号 12500.00", "mode": "clean"},
            },
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["text"] == "合同编号 12500.00"
    assert result["structuredContent"]["provider"] == "v_scheduler"


def test_invalid_base64_returns_tool_error(client):
    response = _rpc(
        client,
        "tools/call",
        {
            "name": "extract_document",
            "arguments": {"source_base64": "not-base64!!", "filename": "a.pdf"},
        },
    )
    result = response.json()["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["type"] == "invalid_base64"


def test_unknown_method_and_notification(client):
    response = _rpc(client, "unknown/method")
    assert response.json()["error"]["code"] == -32601

    notification = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notification.status_code == 202
    assert notification.content == b""
