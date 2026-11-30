from io import BytesIO

import pytest
from PIL import Image

import app.services.ocr_service as ocr_module
from app.services.invoice_service import _build_image_field_bboxes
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


def test_image_field_bboxes_follow_ocr_lines_not_template():
    ocr_lines = [
        {
            "text": "购买方名称: 四川测试科技有限公司",
            "bbox": [[0, 100], [300, 100], [300, 130], [0, 130]],
        },
        {
            "text": "销售方名称: 北京文具用品有限公司",
            "bbox": [[0, 200], [300, 200], [300, 230], [0, 230]],
        },
        {
            "text": "开票日期: 2026年11月30日",
            "bbox": [[0, 300], [300, 300], [300, 330], [0, 330]],
        },
    ]
    fields = {
        "buyer_name": "四川测试科技有限公司",
        "seller_name": "北京文具用品有限公司",
        "issue_date": "2026-11-30",
    }

    bboxes = _build_image_field_bboxes(ocr_lines, fields, (600, 400))

    assert bboxes["buyer_name"] == [0.0, 0.25, 0.5, 0.325]
    assert bboxes["seller_name"] == [0.0, 0.5, 0.5, 0.575]
    assert bboxes["issue_date"] == [0.0, 0.75, 0.5, 0.825]
    # Unmatched fields must be empty so the frontend does not reuse its
    # generic e-invoice template box for this image.
    assert bboxes["invoice_number"] == []
    assert bboxes["item_name"] == []
