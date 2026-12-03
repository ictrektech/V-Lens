"""Worker-mode surface: scheduler handshake and channel credential."""

import base64
import json

from fastapi.testclient import TestClient

from app import worker
from app.config import get_settings


def _encoded(config: dict) -> str:
    return base64.b64encode(json.dumps(config).encode()).decode()


def test_capabilities_requires_the_channel_credential(monkeypatch):
    """/scheduler/capabilities answers only with the deployment credential."""
    monkeypatch.setenv(
        "V_SCHEDULER_BACKEND_CONFIG_B64",
        _encoded({"mode": worker.WORKER_MODE, "endpoint_key": "secret"}),
    )
    monkeypatch.delenv("V_SCHEDULER_BACKEND_CHANNEL_TOKEN", raising=False)
    monkeypatch.setattr(worker, "schedule_model_provisioning", lambda _s: None)

    async def model_ready(_settings):
        return True

    monkeypatch.setattr(worker, "_model_ready", model_ready)
    get_settings.cache_clear()
    client = TestClient(worker.app)

    denied = client.get("/scheduler/capabilities")
    assert denied.status_code == 401

    granted = client.get(
        "/scheduler/capabilities", headers={"Authorization": "Bearer secret"}
    )
    assert granted.status_code == 200
    body = granted.json()
    assert body["protocol_version"] == 1
    assert body["tasks"] == ["ocr"]
    assert body["model_ready"] is True

    get_settings.cache_clear()


def test_channel_token_is_accepted_as_an_alternative_credential(monkeypatch):
    """V_SCHEDULER_BACKEND_CHANNEL_TOKEN (Image Studio) also grants access."""
    monkeypatch.setenv(
        "V_SCHEDULER_BACKEND_CONFIG_B64",
        _encoded({"mode": worker.WORKER_MODE, "endpoint_key": "secret"}),
    )
    monkeypatch.setenv("V_SCHEDULER_BACKEND_CHANNEL_TOKEN", "channel-token")
    monkeypatch.setattr(worker, "schedule_model_provisioning", lambda _s: None)

    async def model_ready(_settings):
        return False

    monkeypatch.setattr(worker, "_model_ready", model_ready)
    get_settings.cache_clear()
    client = TestClient(worker.app)

    granted = client.get(
        "/scheduler/capabilities", headers={"Authorization": "Bearer channel-token"}
    )
    assert granted.status_code == 200

    get_settings.cache_clear()


def test_model_hub_probe_reports_the_shared_mount(monkeypatch):
    """The scheduler probes this route to choose shared vs. copy transport."""
    monkeypatch.setenv("V_SCHEDULER_BACKEND_CHANNEL_TOKEN", "channel-token")
    monkeypatch.setattr(worker, "schedule_model_provisioning", lambda _s: None)
    monkeypatch.setattr(worker, "_shared_model_ready", lambda _settings: True)
    get_settings.cache_clear()
    client = TestClient(worker.app)

    assert client.get("/scheduler/model-hub").status_code == 401
    granted = client.get(
        "/scheduler/model-hub", headers={"Authorization": "Bearer channel-token"}
    )
    assert granted.status_code == 200
    assert granted.json() == {"state": "ready"}

    get_settings.cache_clear()
