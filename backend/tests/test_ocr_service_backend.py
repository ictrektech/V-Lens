from io import BytesIO

import httpx
import pytest
from PIL import Image

import app.services.ocr_service as ocr_module
from app.services.invoice_service import _build_image_field_bboxes
from app.services.ocr_service import OCRService
from app.services.vos_token import reset_vos_token, set_vos_token


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _RoutingClient:
    """Fake httpx client answering by URL for self-registration flows."""

    def __init__(self, routes, calls):
        self._routes = routes
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _dispatch(self, method, url, **kwargs):
        self._calls.append({"method": method, "url": url, **kwargs})
        for pattern, (payload, status) in self._routes.items():
            if url.endswith(pattern):
                return _FakeResponse(payload, status)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, headers=None):
        return self._dispatch("GET", url, headers=headers)

    def post(self, url, headers=None, data=None, files=None, json=None):
        return self._dispatch("POST", url, headers=headers, data=data, files=files, json=json)

    def put(self, url, headers=None, json=None):
        return self._dispatch("PUT", url, headers=headers, json=json)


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


class _RecordingClient:
    """Fake httpx client capturing a V-Scheduler OCR request."""

    def __init__(self, payload, calls):
        self._payload = payload
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url, headers=None, data=None, files=None):
        self._calls.append(
            {"url": url, "headers": headers, "data": data, "files": files}
        )
        return _FakeResponse(self._payload)


def test_v_scheduler_ocr_maps_blocks_to_pixel_lines(monkeypatch):
    """V-Scheduler OCR must keep the pixel-space line contract.

    The invoice pipeline locates fields by OCR line boxes, so normalized
    polygons from the gateway are scaled back to source-image pixels here.
    The caller's VOS token is forwarded per request, never stored.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "ml-server/PP-OCRv5_server")
    ocr_module.get_settings.cache_clear()
    handle = set_vos_token("user-token")
    payload = {
        "object": "ocr.result",
        "coordinate_space": "normalized",
        "blocks": [
            {
                "text": "发票号码",
                "polygon": [[0.1, 0.1], [0.7, 0.1], [0.7, 0.3], [0.1, 0.3]],
                "confidence": 0.95,
            },
            {
                "text": "合计",
                "polygon": [[0.1, 0.4], [0.5, 0.4], [0.5, 0.6], [0.1, 0.6]],
                "confidence": 0.9,
            },
        ],
    }
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx, "Client", lambda *a, **kw: _RecordingClient(payload, calls)
    )

    try:
        service = OCRService()
        service._ocr = object()  # V-Scheduler mode must never touch in-process PaddleOCR.
        image = Image.new("RGB", (200, 100), "white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")

        text, confidence, lines = service.process_image(buffer.getvalue())
    finally:
        reset_vos_token(handle)
        ocr_module.get_settings.cache_clear()

    request = calls[0]
    assert request["url"] == "http://v-scheduler:8080/v1/ocr"
    assert request["headers"]["Authorization"] == "Bearer user-token"
    assert request["data"]["model"] == "ml-server/PP-OCRv5_server"
    assert request["files"]["image"][2] == "image/png"
    assert lines[0]["bbox"] == [[20, 10], [140, 10], [140, 30], [20, 30]]
    assert lines[0]["confidence"] == pytest.approx(95.0)
    assert text == "发票号码\n合计"
    assert confidence == pytest.approx(92.5)


def test_v_scheduler_ocr_without_polygon_keeps_text_only(monkeypatch):
    """A vision-language backend returns no polygons; text must still flow.

    Line items disappear (no boxes to map fields onto) but the combined text
    stays complete so field extraction from raw text keeps working.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/PaddleOCR-VL-1.5")
    ocr_module.get_settings.cache_clear()
    handle = set_vos_token("user-token")
    payload = {
        "object": "ocr.result",
        "coordinate_space": None,
        "blocks": [{"text": "发票号码 12345678", "polygon": None, "confidence": None}],
    }
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx, "Client", lambda *a, **kw: _RecordingClient(payload, calls)
    )

    try:
        service = OCRService()
        service._ocr = object()
        image = Image.new("RGB", (200, 100), "white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")

        text, confidence, lines = service.process_image(buffer.getvalue())
    finally:
        reset_vos_token(handle)
        ocr_module.get_settings.cache_clear()

    assert text == "发票号码 12345678"
    assert lines == []
    assert confidence == pytest.approx(0.0)


def test_v_scheduler_model_self_registered_on_first_use(monkeypatch):
    """A fresh deployment must self-register its missing OCR model.

    On first OCR use the service checks the V-Scheduler catalog; when the
    configured model is absent it registers an openai upstream with the
    caller's VOS token and the ocr/vision capabilities that /v1/ocr routing
    requires, then best-effort releases the scheduler binding. A non-admin
    caller still gets its OCR request attempted after registration.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/PaddleOCR-VL-1.5")
    monkeypatch.setenv(
        "V_SCHEDULER_OCR_UPSTREAM_URL", "http://v-scheduler-ocr:8000/v1"
    )
    ocr_module.get_settings.cache_clear()
    ocr_module._ensured_v_scheduler_models.clear()
    handle = set_vos_token("user-token")
    ocr_payload = {
        "object": "ocr.result",
        "coordinate_space": None,
        "blocks": [{"text": "发票号码 12345678", "polygon": None, "confidence": None}],
    }
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _RoutingClient(
            {
                "/v1/models": ({"data": [{"id": "other/model"}]}, 200),
                "/api/v1/upstreams": ({"id": "paddleocr-vl"}, 201),
                "/api/v1/model-routing": ({}, 403),
                "/v1/ocr": (ocr_payload, 200),
            },
            calls,
        ),
    )

    try:
        service = OCRService()
        service._ocr = object()
        image = Image.new("RGB", (200, 100), "white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")

        text, _confidence, _lines = service.process_image(buffer.getvalue())
    finally:
        reset_vos_token(handle)
        ocr_module.get_settings.cache_clear()

    registration = next(c for c in calls if c["url"].endswith("/api/v1/upstreams"))
    assert registration["headers"]["Authorization"] == "Bearer user-token"
    assert registration["json"]["base_url"] == "http://v-scheduler-ocr:8000/v1"
    assert registration["json"]["protocol"] == "paddleocr"
    assert registration["json"]["api_key"]
    model = registration["json"]["models"][0]
    assert model["id"] == "PaddleOCR-VL-1.5"
    assert model["capabilities"] == ["ocr"]
    assert model["endpoints"] == ["ocr"]
    release = next(c for c in calls if c["url"].endswith("/api/v1/model-routing"))
    assert release["json"] == {"model_id": "paddleocr-vl/PaddleOCR-VL-1.5", "direct": True}
    # The OCR call still went out after registration.
    assert calls[-1]["url"].endswith("/v1/ocr")
    assert text == "发票号码 12345678"


def test_v_scheduler_model_present_in_catalog_skips_registration(monkeypatch):
    """An existing catalog model must not be re-registered.

    Platform-provided models such as ml-server/PP-OCRv5_server are discovered
    by the gateway itself; the self-registration path must stay idle for them.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "ml-server/PP-OCRv5_server")
    ocr_module.get_settings.cache_clear()
    ocr_module._ensured_v_scheduler_models.clear()
    handle = set_vos_token("user-token")
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _RoutingClient(
            {
                "/v1/models": (
                    {"data": [{"id": "manual/PaddleOCR-VL-1.5"}, {"id": "ml-server/PP-OCRv5_server"}]},
                    200,
                ),
                "/api/v1/upstreams": ({"id": "should-not-register"}, 201),
                "/v1/ocr": (
                    {
                        "object": "ocr.result",
                        "coordinate_space": "normalized",
                        "blocks": [
                            {
                                "text": "合计",
                                "polygon": [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]],
                                "confidence": 0.9,
                            }
                        ],
                    },
                    200,
                ),
            },
            calls,
        ),
    )

    try:
        service = OCRService()
        service._ocr = object()
        image = Image.new("RGB", (100, 100), "white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")

        service.process_image(buffer.getvalue())
    finally:
        reset_vos_token(handle)
        ocr_module.get_settings.cache_clear()

    assert not any(c["url"].endswith("/api/v1/upstreams") for c in calls)


def test_v_scheduler_failure_falls_back_to_in_process_ocr(monkeypatch):
    """OCR must survive a V-Scheduler outage.

    Devices without a reachable V-Scheduler OCR model still have the
    in-process backend baked into the image; when the gateway call fails the
    pipeline falls back to it instead of failing the invoice.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/PaddleOCR-VL-1.5")
    ocr_module.get_settings.cache_clear()
    ocr_module._ensured_v_scheduler_models.clear()
    handle = set_vos_token("user-token")

    class _DownClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **kw):
            raise httpx.ConnectError("gateway down")

    monkeypatch.setattr(
        ocr_module.httpx, "Client", lambda *a, **kw: _DownClient()
    )

    class _FakePaddle:
        def ocr(self, pixels, cls=True):
            # Real PaddleOCR v2 shape: result = [page]; page holds items of
            # [bbox, (text, confidence)].
            return [[
                [[[0, 0], [100, 0], [100, 30], [0, 30]], ("兜底识别", 0.88)],
            ]]

    try:
        service = OCRService()
        service._ocr = _FakePaddle()
        image = Image.new("RGB", (200, 100), "white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")

        text, confidence, lines = service.process_image(buffer.getvalue())
    finally:
        reset_vos_token(handle)
        ocr_module.get_settings.cache_clear()

    assert text == "兜底识别"
    assert confidence == pytest.approx(88.0)
    assert lines[0]["text"] == "兜底识别"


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
