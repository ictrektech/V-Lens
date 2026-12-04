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
        return {"edge": {"method": "download", "runtime_state": "ready"}}

    async def catalog(node):
        assert node == "edge"
        return {}

    async def request(method, path, payload):
        calls.append((method, path, payload))

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr, "catalog", catalog)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    receipt = asyncio.run(managed_ocr.prepare("edge", "glm-ocr", "admin"))
    assert receipt["state"] == "preparing"
    assert calls == [("POST", "ollama-nodes/edge/transfers", {
        "source": "ollama", "model_id": "glm-ocr:q8_0", "method": "download",
    })]


def test_shared_nfs_catalog_does_not_count_as_an_installed_ollama_model(monkeypatch):
    async def request(method, path):
        assert (method, path) == ("GET", "ollama-nodes/spark/models")
        return [
            {"model_id": "ollama://glm-ocr:q8_0", "shared_read_only": True},
            {"model_id": "ollama://deepseek-ocr:3b", "weight_transport": "nfs"},
        ]

    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    assert asyncio.run(managed_ocr.installed("spark")) == {"ollama://deepseek-ocr:3b"}


def test_ready_models_share_one_ocr_upstream(monkeypatch):
    calls = []

    async def status(*, auto_prepare):
        assert auto_prepare
        return [
            ("edge-a", {"name": "Edge A", "method": "download"}, {"ollama://glm-ocr:q8_0"}),
            ("edge-b", {"name": "Edge B", "method": "nfs"}, {"ollama://deepseek-ocr:3b"}),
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


def test_weight_source_switch_rejects_previous_source_and_nfs_revision():
    shared = {"weight_transport": "nfs", "shared_revision": "sha256:old"}
    primary = {"version": "sha256:new"}
    assert not managed_ocr.matches_weights(shared, "download", primary)
    assert not managed_ocr.matches_weights(shared, "ssh", primary)
    assert not managed_ocr.matches_weights(shared, "nfs", primary)
    assert managed_ocr.matches_weights({**shared, "shared_revision": primary["version"]}, "nfs", primary)


def test_nfs_weights_queue_automatically_once_primary_has_verified_revision(monkeypatch):
    calls = []
    native = "ollama://glm-ocr:q8_0"

    async def targets():
        return {
            managed_ocr.PRIMARY: {"method": "download", "runtime_state": "ready"},
            "spark": {"method": "nfs", "runtime_state": "ready", "nfs_available": True},
        }

    async def catalog(node):
        return {native: {"version": "sha256:verified"}} if node == managed_ocr.PRIMARY else {}

    async def request(method, path, payload=None):
        calls.append((method, path, payload))
        return {"items": []}

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr, "catalog", catalog)
    monkeypatch.setattr(managed_ocr, "_retry_after", {})
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    asyncio.run(managed_ocr.status(auto_prepare=True))
    assert calls[-1] == ("POST", "ollama-nodes/spark/transfers", {
        "source": "ollama", "model_id": "glm-ocr:q8_0", "method": "nfs",
    })
