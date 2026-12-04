import asyncio

from app.routers import managed_ocr


def test_weight_method_respects_node_configuration():
    runtime = {"placement": "managed"}
    assert managed_ocr.weight_method({"app_model_hub_local": True, "app_model_hub_nfs": True}, runtime) == "download"
    assert managed_ocr.weight_method({"app_model_hub_nfs": True}, runtime) == "nfs"
    assert managed_ocr.weight_method({}, runtime) == "ssh"
    assert managed_ocr.weight_method({}, {"placement": "existing"}) == "download"


def test_local_hub_prepares_weight_on_target_only(monkeypatch):
    calls = []

    async def targets():
        return {"edge": {"method": "download"}}

    async def installed(node):
        assert node == "edge"
        return set()

    async def request(method, path, payload):
        calls.append((method, path, payload))

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr, "installed", installed)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    receipt = asyncio.run(managed_ocr.prepare("edge", "glm-ocr", "admin"))
    assert receipt["state"] == "preparing"
    assert calls == [("POST", "ollama-nodes/edge/transfers", {
        "source": "ollama", "model_id": "glm-ocr:q8_0", "method": "download",
    })]


def test_ready_models_share_one_ocr_upstream(monkeypatch):
    calls = []

    async def status():
        return [
            ("edge-a", {"name": "Edge A"}, {"ollama://glm-ocr:q8_0"}),
            ("edge-b", {"name": "Edge B"}, {"ollama://deepseek-ocr:3b"}),
        ]

    async def upstreams():
        return []

    async def create(payload):
        calls.append(payload)
        return {"id": "managed"}

    async def route(model_id, **kwargs):
        assert kwargs == {"direct": True}
        assert model_id.startswith("managed/")

    monkeypatch.setattr(managed_ocr, "status", status)
    monkeypatch.setattr(managed_ocr, "_registered", {})
    monkeypatch.setattr(managed_ocr, "_candidate", {})
    monkeypatch.setattr(managed_ocr, "_nodes", {})
    monkeypatch.setattr(managed_ocr, "get_or_create_endpoint_key", lambda: "test")
    monkeypatch.setattr(managed_ocr.scheduler_admin, "list_upstreams", upstreams)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "create_upstream", create)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "set_model_routing", route)
    asyncio.run(managed_ocr.synchronize())
    assert len(calls) == 1
    assert calls[0]["name"] == "v-lens-managed-ocr"
    assert {m["id"] for m in calls[0]["models"]} == {
        "glm-ocr--edge-a", "deepseek-ocr--edge-b",
    }
