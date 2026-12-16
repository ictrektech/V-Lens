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


def test_v_scheduler_failure_surfaces_without_in_process_fallback(monkeypatch):
    """Without the in-process engine a gateway outage must surface as an error.

    OCR has exactly the backends the caller configures (OCR_SERVICE_URL,
    V-Scheduler, local ollama). There is no silent Paddle fallback any more, so
    a gateway outage fails the request instead of pretending to recognise.
    """
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/paddleocr-vl")
    ocr_module.get_settings.cache_clear()

    class _DownClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *a, **kw):
            raise httpx.ConnectError("gateway down")

        def post(self, *a, **kw):
            raise httpx.ConnectError("gateway down")

    monkeypatch.setattr(ocr_module.httpx, "Client", lambda *a, **kw: _DownClient())

    service = OCRService()
    image = Image.new("RGB", (200, 100), "white")
    try:
        with pytest.raises(Exception):
            service.process_image(image.tobytes() and b"not-a-real-image")
    finally:
        ocr_module.get_settings.cache_clear()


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


class _LocalOllamaStub:
    def __init__(self, content, calls):
        self._content = content
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None):
        self._calls.append((url, json))
        return _FakeResponse({"response": self._content, "done": True})


def test_local_ollama_uses_completion_endpoint_and_keeps_grounding_boxes(monkeypatch):
    """These GGUF weights are completion models with no chat template.

    The chat endpoint degrades them to a stub answer, and the grounding boxes
    they do return are the only way the pipeline can place a field on the page.
    """
    from app.services.ocr_catalog import CATALOG

    calls = []
    content = (
        "text[[743, 64, 978, 88]]\n"
        "发票号码：26522000001153070206\n"
        "table[[5, 206, 999, 910]]\n"
        '<table>购买方信息<td colspan="4">名称：芯途异构科技（深圳）有限公司<br>'
        "价税合计（大写）<td colspan=\"8\">⊗捌拾捌圆整（小写）¥88.00</table>"
    )
    monkeypatch.setattr(
        ocr_module.httpx, "Client", lambda *a, **kw: _LocalOllamaStub(content, calls)
    )
    settings = type("S", (), {"ocr_ollama_api_url": "http://ollama:11434"})()
    lines = OCRService()._request_local_ollama(
        settings, CATALOG["deepseek-ocr"], Image.new("RGB", (10, 10), "white")
    )

    # The first call may release the model so it reloads with our context size;
    # the recognition call is the one carrying the image.
    generate = [call for call in calls if call[1] and "images" in call[1]]
    assert generate[0][0] == "http://ollama:11434/api/generate"
    assert generate[0][1]["model"] == "deepseek-ocr:3b"
    assert generate[0][1]["prompt"] == CATALOG["deepseek-ocr"].prompt
    assert generate[0][1]["images"]
    assert generate[0][1]["options"]["num_ctx"] == 4096
    texts = [line[1][0] for line in lines]
    assert "发票号码：26522000001153070206" in texts
    # Table cells stay separate so no value swallows the whole page.
    assert "名称：芯途异构科技（深圳）有限公司" in texts
    assert max(len(text) for text in texts) <= 200
    assert lines[0][0] == [[743, 64], [978, 64], [978, 88], [743, 88]]
    assert all(line[1][1] is None for line in lines)


def test_local_ollama_strips_deepseek_grounding_tokens():
    content = (
        "## <|data_start|>发票号码<|data_end|><|sql_functions|>\n"
        "## <|data_start|>12345678<|data_end|><|sql_functions|>\n"
        "<|sql_end|>"
    )
    lines = OCRService._plain_text_lines(content)
    assert [line[1][0] for line in lines] == ["发票号码", "12345678"]



def test_local_model_meta_only_matches_the_local_runtime():
    from app.services.ocr_local import local_model_meta

    local = type(
        "S",
        (),
        {
            "v_scheduler_ocr_upstream_url": "http://ollama:11434/v1",
            "ocr_ollama_api_url": "http://ollama:11434",
        },
    )()
    assert local_model_meta(local, "manual/paddleocr-vl").id == "paddleocr-vl-1.6"
    assert local_model_meta(local, "manual/deepseek-ocr:3b").id == "deepseek-ocr"
    # A pinned worker model must keep going through V-Scheduler.
    assert local_model_meta(local, "manual/deepseek-ocr--edge") is None

    remote = type(
        "S",
        (),
        {
            "v_scheduler_ocr_upstream_url": "http://10.0.0.9:42430/v1",
            "ocr_ollama_api_url": "http://ollama:11434",
        },
    )()
    assert local_model_meta(remote, "manual/paddleocr-vl") is None


def test_paddle_table_markup_becomes_row_text():
    content = (
        "购买方信息<fcel>名称：芯途异构科技（深圳）有限公司<lcel><lcel>"
        "<fcel>销售方信息<fcel>名称：威宁伊莱餐饮店（个体工商户）<nl>"
        "<fcel>项目名称<fcel>金额<fcel>税额<nl>"
        "<fcel>*生产生活服务*餐饮服务<fcel>87.13<fcel>0.87"
    )
    lines = OCRService._plain_text_lines(content)
    texts = [line[1][0] for line in lines]
    assert texts[0] == (
        "购买方信息 | 名称：芯途异构科技（深圳）有限公司 | 销售方信息 | "
        "名称：威宁伊莱餐饮店（个体工商户）"
    )
    assert texts[1] == "项目名称 | 金额 | 税额"
    assert texts[2] == "*生产生活服务*餐饮服务 | 87.13 | 0.87"


def test_pipe_table_rows_keep_row_context_and_drop_separators():
    content = (
        "分类 | 名称 | 纳税人识别号\n"
        "--- | --- | ---\n"
        "价税合计（大写） |   | ¥88.00 |\n"
        "开票人：陈迪 |   |"
    )
    lines = OCRService._plain_text_lines(content)
    texts = [line[1][0] for line in lines]
    assert texts == [
        "分类 | 名称 | 纳税人识别号",
        "价税合计（大写） | ¥88.00",
        "开票人：陈迪",
    ]


def test_image_bands_split_at_blank_gap_and_upscale_small_pages():
    image = Image.new("RGB", (640, 480), "white")
    for x in range(40, 300):
        image.putpixel((x, 60), (0, 0, 0))
        image.putpixel((x, 250), (0, 0, 0))
    bands = OCRService._image_bands(image)
    assert len(bands) == 2
    assert bands[0][1] == 0.0
    assert 0.12 <= bands[0][2] <= 0.38
    assert bands[1][1] == pytest.approx(bands[0][2])
    assert bands[1][2] == 1.0
    assert OCRService._upscale_for_ocr(bands[0][0]).size == (
        bands[0][0].width * 2,
        bands[0][0].height * 2,
    )
    assert OCRService._image_bands(Image.new("RGB", (100, 100), "white"))[0][1:] == (0.0, 1.0)


class _PerCallOllamaStub:
    def __init__(self, contents, calls):
        self._contents = list(contents)
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None):
        self._calls.append((url, json))
        content = ""
        if json and "images" in json:
            content = self._contents.pop(0) if self._contents else ""
        return _FakeResponse({"response": content, "done": True})


def test_local_ollama_retries_header_band_when_header_is_missing(monkeypatch):
    from app.services.ocr_catalog import CATALOG

    image = Image.new("RGB", (800, 600), "white")
    for y in range(40, 80):
        for x in range(50, 750):
            image.putpixel((x, y), (0, 0, 0))
    for y in range(300, 500):
        for x in range(50, 750):
            image.putpixel((x, y), (0, 0, 0))
    calls = []
    stub = _PerCallOllamaStub(
        [
            "text[[10, 20, 900, 200]]\n价税合计 ¥88.00",
            "text[[10, 20, 900, 200]]\n发票号码：26522000001153070206\n开票日期：2026年11月03日",
        ],
        calls,
    )
    monkeypatch.setattr(ocr_module.httpx, "Client", lambda *a, **kw: stub)
    settings = type("S", (), {"ocr_ollama_api_url": "http://ollama:11434"})()
    lines = OCRService()._request_local_ollama(settings, CATALOG["deepseek-ocr"], image)

    generate = [call for call in calls if call[1] and "images" in call[1]]
    assert len(generate) == 2
    assert generate[0][1]["options"]["repeat_penalty"] == pytest.approx(1.1)
    texts = [line[1][0] for line in lines]
    assert texts == [
        "发票号码：26522000001153070206",
        "开票日期：2026年11月03日",
        "价税合计 ¥88.00",
    ]
    # Header band remaps above the full-page line in original coordinates.
    assert lines[0][0][0][1] < lines[-1][0][0][1]


def test_content_crop_trims_outer_margins_and_keeps_full_rect():
    from PIL import ImageDraw

    image = Image.new("RGB", (400, 400), (240, 240, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 60, 320, 300), fill="white")
    draw.rectangle((100, 80, 200, 120), fill="black")
    cropped, rect = OCRService._crop_content(image)
    assert cropped.size == (125, 65)
    assert rect[0] == pytest.approx(88 / 400)
    assert rect[1] == pytest.approx(68 / 400)
    plain = Image.new("RGB", (400, 400), "white")
    plain_cropped, plain_rect = OCRService._crop_content(plain)
    assert plain_cropped is plain
    assert plain_rect == (0.0, 0.0, 1.0, 1.0)
