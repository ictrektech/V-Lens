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
