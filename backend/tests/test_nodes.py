import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.routers import health, managed_ocr, nodes


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("VOS_MODE", "false")
    monkeypatch.setenv("V_SCHEDULER_BASE_URL", "http://scheduler:8080/v1")
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/paddleocr-vl")
    monkeypatch.setenv("V_SCHEDULER_OCR_UPSTREAM_URL", "http://v-scheduler-ollama:11434/v1")
    monkeypatch.setenv("V_SCHEDULER_OCR_PROTOCOL", "openai")
    get_settings.cache_clear()
    app = FastAPI()
    app.include_router(nodes.router)
    app.include_router(health.router, prefix="/api")
    yield TestClient(app)
    get_settings.cache_clear()


def test_available_lists_ready_managed_models(client, monkeypatch):
    """User-level choices expose only ready managed OCR models."""
    monkeypatch.setattr(managed_ocr, "available", lambda: [
        {"model_id": "manual/glm-ocr--thor35", "node_name": "thor35 · GLM-OCR", "profile": ""},
    ])
    body = client.get("/api/nodes/available")
    assert body.status_code == 200
    rows = body.json()["nodes"]
    assert [row["model_id"] for row in rows] == ["manual/glm-ocr--thor35"]
    assert rows[0]["node_name"] == "thor35 · GLM-OCR"


def test_ensure_running_ocr_node_accepts_ready_and_rejects_unknown(monkeypatch):
    monkeypatch.setattr(managed_ocr, "available", lambda: [
        {"model_id": "manual/glm-ocr--thor35", "node_name": "thor35 · GLM-OCR", "profile": ""},
    ])
    node = asyncio.run(nodes.ensure_running_ocr_node("manual/glm-ocr--thor35"))
    assert node == {"model_id": "manual/glm-ocr--thor35", "node_name": "thor35 · GLM-OCR"}

    with pytest.raises(Exception) as exc:
        asyncio.run(nodes.ensure_running_ocr_node("manual/missing"))
    assert getattr(exc.value, "status_code", None) == 409


def test_ocr_model_cards_and_primary_prepare(client, monkeypatch):
    monkeypatch.setenv("OCR_MODEL_REPO", "")
    get_settings.cache_clear()
    cards = client.get("/api/ocr/models").json()["models"]
    # No bundled CPU card any more: the catalog is ollama models only.
    assert [card["source"] for card in cards] == [
        "model-hub", "scheduler-ollama", "scheduler-ollama"
    ]
    assert all(card["source"] != "bundled" for card in cards)
    assert client.post("/api/ocr/model/prepare").status_code == 409

    monkeypatch.setenv("OCR_MODEL_REPO", "example/example-model")
    get_settings.cache_clear()
    started = []
    state = {"state": "failed"}

    def prepare(settings):
        started.append(settings.ocr_model_repo)
        state["state"] = "provisioning"

    monkeypatch.setattr(health.ocr_model_provision, "snapshot", lambda: state.copy())
    monkeypatch.setattr(health.ocr_model_provision, "schedule_model_provisioning", prepare)
    response = client.post("/api/ocr/model/prepare")
    assert response.status_code == 200
    assert response.json()["state"] == "provisioning"
    assert started == ["example/example-model"]


def test_ocr_options_and_selection_use_managed_models(client, monkeypatch):
    monkeypatch.setattr(managed_ocr, "available", lambda: [
        {"model_id": "manual/glm-ocr--thor35", "node_name": "thor35 · GLM-OCR", "profile": ""},
    ])
    from app.routers import settings as settings_router
    saved = {}
    monkeypatch.setattr(settings_router, "_update_env_file", lambda updates: saved.update(updates))
    monkeypatch.setenv("V_SCHEDULER_OCR_OVERRIDE_MODEL", "")
    get_settings.cache_clear()

    options = client.get("/api/nodes/ocr-options").json()
    assert options["current"] == ""
    assert [row["model_id"] for row in options["options"]] == ["manual/glm-ocr--thor35"]

    bad = client.put("/api/nodes/ocr-selection", json={"deployment_id": "manual/missing"})
    assert bad.status_code == 409

    ok = client.put("/api/nodes/ocr-selection", json={"deployment_id": "manual/glm-ocr--thor35"})
    assert ok.status_code == 200
    assert saved["V_SCHEDULER_OCR_OVERRIDE_MODEL"] == "manual/glm-ocr--thor35"
    import os
    os.environ.pop("V_SCHEDULER_OCR_OVERRIDE_MODEL", None)
    get_settings.cache_clear()
