from io import BytesIO

import pytest
from PIL import Image

import app.services.ocr_service as ocr_module
from app.services.ocr_service import OCRService


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload, calls):
        self._payload = payload
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url, files):
        self._calls.append((url, files))
        return _FakeResponse(self._payload)


@pytest.fixture
def remote_ocr_env(monkeypatch):
    monkeypatch.setenv("OCR_SERVICE_URL", "http://127.0.0.1:18100/")
    ocr_module.get_settings.cache_clear()
    yield
    ocr_module.get_settings.cache_clear()


def test_remote_ocr_maps_service_lines_into_invoice_pipeline(remote_ocr_env, monkeypatch):
    payload = {
        "lines": [
            {
                "text": "合计",
                "score": 0.9,
                "bbox": [[10, 40], [60, 40], [60, 60], [10, 60]],
            },
            {
                "text": "发票号码",
                "score": 0.95,
                "bbox": [[10, 10], [70, 10], [70, 30], [10, 30]],
            },
        ]
    }
    calls = []
    monkeypatch.setattr(ocr_module.httpx, "Client", lambda *a, **kw: _FakeClient(payload, calls))

    service = OCRService()
    service._ocr = object()  # Remote mode must never touch PaddleOCR.
    image = Image.new("RGB", (100, 100), "white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")

    text, confidence, lines = service.process_image(buffer.getvalue())

    assert calls[0][0] == "http://127.0.0.1:18100/ocr"
    assert calls[0][1]["file"][2] == "image/png"
    assert text == "发票号码\n合计"
    assert confidence == pytest.approx(92.5)
    assert [line["text"] for line in lines] == ["发票号码", "合计"]
    assert lines[0]["confidence"] == pytest.approx(95.0)
    assert lines[0]["bbox"] == payload["lines"][1]["bbox"]
    assert lines[0]["center_y"] == pytest.approx(20.0)
