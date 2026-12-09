"""HTTP tests for the built-in PaddleOCR serving endpoint (POST /ocr)."""

import base64
from io import BytesIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.routers import ocr_endpoint


class _FakeOCRService:
    def process_image(self, image_data, ocr_model=None):
        lines = [
            {
                "text": "发票号码 12345678",
                "confidence": 96.5,
                "bbox": [[10, 20], [200, 20], [200, 50], [10, 50]],
            }
        ]
        return "发票号码 12345678", 96.5, lines

    def process_pdf(self, pdf_data, ocr_model=None):
        raise AssertionError("PDF path must not run for image uploads")


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("V_LENS_OCR_ENDPOINT_KEY", "test-endpoint-key")
    monkeypatch.setattr(ocr_endpoint, "get_ocr_service", lambda: _FakeOCRService())
    app = FastAPI()
    app.include_router(ocr_endpoint.router)
    with TestClient(app) as test_client:
        yield test_client


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (220, 80), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _payload() -> dict:
    return {
        "file": base64.b64encode(_png_bytes()).decode(),
        "fileType": 1,
        "visualize": False,
    }


def test_ocr_endpoint_rejects_missing_or_wrong_key(client):
    assert client.post("/ocr", json=_payload()).status_code == 401
    bad = {"Authorization": "Bearer wrong-key"}
    assert client.post("/ocr", json=_payload(), headers=bad).status_code == 401


def test_ocr_endpoint_serves_paddle_protocol(client):
    response = client.post(
        "/ocr",
        json=_payload(),
        headers={"Authorization": "Bearer test-endpoint-key"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["errorCode"] == 0
    pruned = payload["result"]["ocrResults"][0]["prunedResult"]
    assert pruned["rec_texts"] == ["发票号码 12345678"]
    assert pruned["rec_polys"] == [[[10.0, 20.0], [200.0, 20.0], [200.0, 50.0], [10.0, 50.0]]]
    # Gateway contract: confidence in 0..1 so upstream consumers scale it.
    assert pruned["rec_scores"] == [0.965]


def test_ocr_endpoint_requires_file(client):
    response = client.post(
        "/ocr",
        json={"fileType": 1},
        headers={"Authorization": "Bearer test-endpoint-key"},
    )
    assert response.status_code == 400


def test_v_lens_auto_preserves_text_only_lines_and_caller_access(client, monkeypatch):
    from types import SimpleNamespace

    from app.services import invoice_service

    async def cascade(content, kind, *, ocr_mode, access_token):
        assert content == _png_bytes()
        assert kind == "png"
        assert ocr_mode == "auto"
        assert access_token == "caller-fixture"
        return SimpleNamespace(
            raw_text="Text with geometry\nVision text without geometry",
            lines=[{
                "text": "Text with geometry",
                "bbox": [[0, 0], [30, 0], [30, 20], [0, 20]],
                "confidence": 90,
            }],
        )

    monkeypatch.setattr(invoice_service, "run_ocr_pipeline", cascade)
    caller = {"X-VScheduler-OCR-Caller": "caller-fixture"}
    assert client.post("/ocr-auto/ocr", json=_payload(), headers=caller).status_code == 401
    headers = {**caller, "Authorization": "Bearer test-endpoint-key"}
    response = client.post("/ocr-auto/ocr", json=_payload(), headers=headers)
    assert response.status_code == 200
    result = response.json()["result"]["ocrResults"][0]["prunedResult"]
    assert result["rec_texts"] == ["Text with geometry", "Vision text without geometry"]
    assert result["rec_polys"] == [[[0, 0], [30, 0], [30, 20], [0, 20]], None]
    assert result["rec_scores"] == [0.9, None]
    assert client.post("/ocr-auto/ocr", json={"file": "!!!!"}, headers=headers).status_code == 400
    assert client.post("/ocr-auto/ocr", json={**_payload(), "fileType": 0}, headers=headers).status_code == 415


def test_v_lens_auto_registers_and_renews_with_full_recovery_payload(monkeypatch):
    import asyncio

    calls = []

    async def request(method, path, payload, *, base):
        calls.append((method, path, payload, base))
        return {"status": "online"}

    async def stop_after_renewal(interval):
        assert interval == 30
        if len(calls) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(ocr_endpoint.scheduler_admin, "gateway_base", lambda: "http://fixture/api/v1")
    monkeypatch.setattr(ocr_endpoint.scheduler_admin, "request", request)
    monkeypatch.setattr(ocr_endpoint.asyncio, "sleep", stop_after_renewal)
    monkeypatch.setattr(ocr_endpoint, "get_or_create_endpoint_key", lambda: "endpoint-fixture")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ocr_endpoint.reconcile_auto_registration())

    first, second = calls
    assert first[1] == "registrations"
    assert second[1] == "registrations/registered-v-lens-auto/heartbeat"
    assert first[2] == second[2]
    assert first[2]["base_url"] == "http://v-lens:18080/ocr-auto"
    assert first[2]["models"] == [{"id": "v-lens-auto", "capabilities": ["ocr"], "endpoints": ["ocr"]}]
    assert first[2]["heartbeat_timeout_seconds"] == 90
    assert first[2]["scheduler"] == {"mode": "direct"}


@pytest.mark.parametrize("model", ["auto", "v-lens-auto", "registered/v-lens-auto"])
def test_v_lens_ocr_refuses_recursive_gateway_models(model):
    from app.services.ocr_service import OCRService

    with pytest.raises(ValueError, match="concrete downstream model"):
        OCRService()._request_v_scheduler_ocr(Image.new("RGB", (1, 1)), None, model)
