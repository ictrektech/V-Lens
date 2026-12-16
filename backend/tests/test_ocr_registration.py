"""Startup registration tests for the configured OCR upstream."""

import httpx
import pytest

import app.services.ocr_service as ocr_module
from app.config import get_settings


class _GatewayStub:
    """Fake httpx client for the V-Scheduler management + inference API."""

    def __init__(self, responses, calls):
        self._responses = responses
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _record(self, method, url, **kwargs):
        call = {"method": method, "url": url}
        call.update(kwargs)
        self._calls.append(call)
        for (m, suffix), payload in self._responses.items():
            if method == m and url.endswith(suffix):
                return _StubResponse(payload)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, headers=None):
        return self._record("GET", url, headers=headers)

    def post(self, url, headers=None, json=None):
        return self._record("POST", url, headers=headers, json=json)

    def put(self, url, headers=None, json=None):
        return self._record("PUT", url, headers=headers, json=json)


class _StubResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = ""

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


@pytest.fixture()
def settings(monkeypatch):
    monkeypatch.setenv("VOS_MODE", "true")
    monkeypatch.setenv("OCR_SERVICE_URL", "")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/paddleocr-vl")
    monkeypatch.setenv("V_SCHEDULER_OCR_UPSTREAM_URL", "http://v-scheduler-ollama:11434/v1")
    monkeypatch.setenv("V_SCHEDULER_OCR_PROTOCOL", "openai")
    ocr_module.get_settings.cache_clear()
    yield ocr_module.get_settings()
    ocr_module.get_settings.cache_clear()


def test_registration_registers_then_releases(settings, monkeypatch):
    """Startup registration must register the endpoint and release routing.

    Uses the platform-injected admin token; the ollama upstream is advertised
    with the openai protocol (chat_completions + ocr endpoints) and the shared
    endpoint key as upstream api_key.
    """
    monkeypatch.setattr(ocr_module, "registration_models", lambda _settings: [])
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _GatewayStub(
            {
                ("GET", "/api/v1/upstreams"): {"upstreams": []},
                ("POST", "/api/v1/upstreams"): {"id": "v-lens-ocr"},
                ("PUT", "/api/v1/model-routing"): {},
            },
            calls,
        ),
    )

    assert ocr_module.register_configured_ocr_model(settings, "admin-token") is True

    registration = next(
        c for c in calls if c["method"] == "POST" and c["url"].endswith("/api/v1/upstreams")
    )
    assert registration["headers"]["Authorization"] == "Bearer admin-token"
    # Regression: the management API lives at the gateway origin root — joining
    # it onto the inference base (/v1) produced /v1/api/v1/... (404) and the
    # registration silently never happened.
    assert registration["url"] == "http://v-scheduler:8080/api/v1/upstreams"
    assert registration["json"]["protocol"] == "openai"
    assert registration["json"]["base_url"] == "http://v-scheduler-ollama:11434/v1"
    assert registration["json"]["api_key"]
    assert registration["json"]["models"][0] == {
        "id": "paddleocr-vl",
        "capabilities": ["ocr", "vision"],
        "endpoints": ["chat_completions", "ocr"],
    }
    release = next(c for c in calls if c["url"].endswith("/api/v1/model-routing"))
    assert release["url"] == "http://v-scheduler:8080/api/v1/model-routing"
    assert release["json"] == {"model_id": "v-lens-ocr/paddleocr-vl", "direct": True}


def test_registration_is_idempotent_for_existing_model(settings, monkeypatch):
    """A model already in the catalog must not be registered twice.

    The routing release still runs so a model registered earlier by a
    non-admin caller gets admitted once an admin-privileged startup happens.
    """
    monkeypatch.setattr(ocr_module, "registration_models", lambda _settings: [])
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _GatewayStub(
            {
                ("GET", "/api/v1/upstreams"): {
                    "upstreams": [
                        {"id": "v-lens-ocr", "name": "v-lens-ocr", "model_ids": ["paddleocr-vl"]}
                    ]
                },
                ("PUT", "/api/v1/upstreams/v-lens-ocr"): {},
                ("PUT", "/api/v1/model-routing"): {},
            },
            calls,
        ),
    )

    assert ocr_module.register_configured_ocr_model(settings, "admin-token") is True

    assert not any(
        c["method"] == "POST" and c["url"].endswith("/api/v1/upstreams") for c in calls
    )
    # A recreated app regenerates its endpoint key, so the existing upstream's
    # stored api_key must be refreshed or forwarded OCR calls fail with 401.
    refresh = next(
        c
        for c in calls
        if c["method"] == "PUT" and c["url"].endswith("/api/v1/upstreams/v-lens-ocr")
    )
    assert refresh["json"]["protocol"] == "openai"
    assert refresh["json"]["api_key"]
    release = next(c for c in calls if c["url"].endswith("/api/v1/model-routing"))
    assert release["json"] == {"model_id": "v-lens-ocr/paddleocr-vl", "direct": True}


def test_registration_does_not_adopt_a_foreign_upstream(settings, monkeypatch):
    """Another app exposing the same model id must never be rewritten.

    The catalog can hold several upstreams advertising ``paddleocr-vl`` (the
    platform ollama instance is one of them). Matching on the model id adopted
    whichever row came first and overwrote its base_url, silently breaking the
    other app's OCR.
    """
    monkeypatch.setattr(ocr_module, "registration_models", lambda _settings: [])
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _GatewayStub(
            {
                ("GET", "/api/v1/upstreams"): {
                    "upstreams": [
                        {"id": "someone-else", "name": "paddleocr-vl", "model_ids": ["paddleocr-vl"]}
                    ]
                },
                ("POST", "/api/v1/upstreams"): {"id": "v-lens-ocr"},
                ("PUT", "/api/v1/model-routing"): {},
            },
            calls,
        ),
    )

    assert ocr_module.register_configured_ocr_model(settings, "admin-token") is True

    assert not any(
        c["method"] == "PUT" and c["url"].endswith("/api/v1/upstreams/someone-else")
        for c in calls
    ), "a foreign upstream was rewritten"
    registration = next(
        c for c in calls if c["method"] == "POST" and c["url"].endswith("/api/v1/upstreams")
    )
    assert registration["json"]["name"] == "v-lens-ocr"


def test_registration_publishes_every_local_ollama_model(settings, monkeypatch):
    """The local upstream must expose all installed catalog models.

    Auto can only address `manual/<tag>` for models the same upstream declares;
    publishing just the configured one made every other local model unreachable
    while still looking installed in the UI.
    """
    monkeypatch.setattr(
        ocr_module,
        "registration_models",
        lambda _settings: [
            ("paddleocr-vl", "PaddleOCR-VL 1.6"),
            ("deepseek-ocr:3b", "DeepSeek-OCR 3B"),
        ],
    )
    monkeypatch.setattr(settings, "v_scheduler_ocr_model", "manual/paddleocr-vl")
    calls = []
    monkeypatch.setattr(
        ocr_module.httpx,
        "Client",
        lambda *a, **kw: _GatewayStub(
            {
                ("GET", "/api/v1/upstreams"): {"upstreams": []},
                ("POST", "/api/v1/upstreams"): {"id": "v-lens-ocr"},
                ("PUT", "/api/v1/model-routing"): {},
            },
            calls,
        ),
    )

    assert ocr_module.register_configured_ocr_model(settings, "admin-token") is True

    registration = next(
        c for c in calls if c["method"] == "POST" and c["url"].endswith("/api/v1/upstreams")
    )
    declared = [model["id"] for model in registration["json"]["models"]]
    assert declared == ["paddleocr-vl", "deepseek-ocr:3b"]
    released = [
        c["json"]["model_id"]
        for c in calls
        if c["method"] == "PUT" and c["url"].endswith("/api/v1/model-routing")
    ]
    assert released == [
        "v-lens-ocr/paddleocr-vl",
        "v-lens-ocr/deepseek-ocr:3b",
    ]


def test_schedule_skips_without_context_token(settings, monkeypatch):
    """No injected token (e.g. standalone mode) means no registration attempt."""
    monkeypatch.setattr(ocr_module, "read_context_token", lambda: "")
    started = []
    monkeypatch.setattr(
        ocr_module.threading, "Thread", lambda **kw: started.append(kw) or type("T", (), {"start": lambda self: None})()
    )

    ocr_module.schedule_background_registration(settings)

    assert started == []


def test_schedule_starts_background_registration(settings, monkeypatch):
    """With the injected token present, startup spawns the retry thread."""
    monkeypatch.setattr(ocr_module, "read_context_token", lambda: "context-token")
    started = []

    class _FakeThread:
        def __init__(self, **kwargs):
            started.append(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(ocr_module.threading, "Thread", _FakeThread)

    ocr_module.schedule_background_registration(settings)

    assert len(started) == 1
    assert started[0]["args"] == (settings, "context-token")
    assert started[0]["daemon"] is True


def test_fresh_registration_carries_inference_key():
    """The shared endpoint key must exist so forwarded calls authenticate."""
    from app.services.ocr_endpoint import get_or_create_endpoint_key

    assert len(get_or_create_endpoint_key()) >= 16


def test_endpoint_key_persists_beside_env_file(tmp_path, monkeypatch):
    """The key must survive restarts, so it lives on the mounted data volume."""
    from app.services.ocr_endpoint import get_or_create_endpoint_key

    monkeypatch.setenv("INVOICE_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.delenv("V_LENS_OCR_ENDPOINT_KEY", raising=False)
    first = get_or_create_endpoint_key()
    second = get_or_create_endpoint_key()
    assert first == second
    key_path = tmp_path / ".ocr-endpoint-key"
    assert key_path.read_text(encoding="utf-8").strip() == first
    # Plaintext secrets must not be group/world readable.
    assert key_path.stat().st_mode & 0o777 == 0o600


def test_endpoint_key_tightens_legacy_world_readable_file(tmp_path, monkeypatch):
    """A key file created before the 0600 rule gets tightened on read."""
    import os

    from app.services.ocr_endpoint import get_or_create_endpoint_key

    monkeypatch.setenv("INVOICE_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.delenv("V_LENS_OCR_ENDPOINT_KEY", raising=False)
    legacy = tmp_path / ".ocr-endpoint-key"
    legacy.write_text("legacy-key", encoding="utf-8")
    os.chmod(legacy, 0o644)

    assert get_or_create_endpoint_key() == "legacy-key"
    assert legacy.stat().st_mode & 0o777 == 0o600
