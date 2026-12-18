import asyncio

import httpx
from fastapi import HTTPException

from app.routers import managed_ocr
from app.services import scheduler_admin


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

    async def status():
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


def test_nfs_weights_require_explicit_prepare(monkeypatch):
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
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    asyncio.run(managed_ocr.status())
    assert calls == []
    receipt = asyncio.run(managed_ocr.prepare("spark", "glm-ocr", "admin"))
    assert receipt == {"state": "preparing"}
    assert ("GET", "ollama-nodes/spark/transfers", None) in calls
    assert calls[-1] == ("POST", "ollama-nodes/spark/transfers", {
        "source": "ollama", "model_id": "glm-ocr:q8_0", "method": "nfs",
    })


def test_targets_preserve_scheduler_state_and_error(monkeypatch):
    async def request(method, path):
        assert (method, path) == ("GET", "ollama-nodes")
        return {"items": [
            {"node_id": "192", "state": "remove_failed",
             "last_error": "OLLAMA_NODE_UNAVAILABLE", "owner": "app-1"},
            {"node_id": "193", "state": "ready", "weight_reconfiguring": True},
        ]}

    async def list_nodes():
        return {"items": [
            {"id": "primary", "profile": ""},
            {"id": "192", "name": "node-192", "profile": "arm"},
            {"id": "193", "name": "node-193", "profile": "arm"},
            {"id": "194", "name": "node-194", "profile": "arm"},
            {"id": "195", "name": "node-195", "profile": "arm",
             "app_model_hub_local": True},
            {"id": "local-node", "name": "a6000", "profile": "amd-cuda",
             "access_mode": "local"},
        ]}

    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "list_nodes", list_nodes)
    rows = asyncio.run(managed_ocr.targets())
    # The raw scheduler state must reach the frontend verbatim: collapsing
    # remove_failed into a generic "failed" hides the platform-fix path.
    assert rows["192"]["runtime_state"] == "remove_failed"
    assert rows["192"]["last_error"] == "OLLAMA_NODE_UNAVAILABLE"
    assert rows["192"]["local"] is False
    assert rows["193"]["runtime_state"] == "pending"
    assert rows["193"]["last_error"] is None
    assert rows["194"]["runtime_state"] == "missing"
    assert rows["195"]["local"] is True
    assert "local-node" not in rows


def test_scheduler_error_exposes_request_id():
    response = httpx.Response(
        409, json={"code": "BUSY", "request_id": "req-7", "msg": "deploy in flight"})
    try:
        scheduler_admin._data(response)
        raise AssertionError("expected SchedulerError")
    except scheduler_admin.SchedulerError as error:
        assert error.detail == "BUSY"
        assert error.extras == {"request_id": "req-7", "msg": "deploy in flight"}


def test_ensure_runtime_blocks_failed_runtime_without_scheduler_call(monkeypatch):
    async def targets():
        return {"192": {"method": "ssh", "runtime_state": "remove_failed",
                        "last_error": "OLLAMA_NODE_UNAVAILABLE", "local": False}}

    async def request(*args, **kwargs):
        raise AssertionError("scheduler deploy must not be called for failed runtimes")

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    try:
        asyncio.run(managed_ocr.ensure_runtime("192", "managed", "admin"))
        raise AssertionError("expected HTTPException")
    except HTTPException as error:
        assert error.status_code == 409
        assert error.detail["code"] == "OCR_NODE_RUNTIME_NEEDS_PLATFORM_FIX"
        assert error.detail["state"] == "remove_failed"
        assert error.detail["last_error"] == "OLLAMA_NODE_UNAVAILABLE"


def test_ensure_runtime_translates_scheduler_code_and_keeps_request_id(monkeypatch):
    async def targets():
        return {"192": {"method": "ssh", "runtime_state": "missing", "local": False}}

    calls = []

    async def request(method, path, payload=None):
        calls.append((method, path))
        raise scheduler_admin.SchedulerError(
            409, "BUSY", {"request_id": "req-42", "msg": "deploy in flight"})

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    try:
        asyncio.run(managed_ocr.ensure_runtime("192", "managed", "admin"))
        raise AssertionError("expected HTTPException")
    except HTTPException as error:
        assert error.status_code == 409
        assert error.detail == {"code": "BUSY", "request_id": "req-42"}
    assert calls == [("PUT", "ollama-nodes/192?mode=managed")]


def test_ensure_runtime_passes_ready_runtime_through(monkeypatch):
    async def targets():
        return {"192": {"method": "ssh", "runtime_state": "ready", "local": False}}

    async def request(method, path, payload=None):
        assert (method, path) == ("PUT", "ollama-nodes/192?mode=existing")
        return {"state": "ready"}

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    receipt = asyncio.run(managed_ocr.ensure_runtime("192", "existing", "admin"))
    assert receipt == {"state": "ready"}


def test_progress_returns_scheduler_byte_progress(monkeypatch):
    async def request(method, path):
        assert (method, path) == ("GET", "ollama-nodes/192/transfers")
        return {"items": [
            {"model_id": "ollama://deepseek-ocr:3b", "state": "running",
             "bytes_received": 256, "bytes_total": 1024},
            {"model_id": "ollama://glm-ocr:q8_0", "state": "failed"},
        ]}

    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    result = asyncio.run(managed_ocr.progress("192"))
    assert result["ollama://deepseek-ocr:3b"] == {
        "state": "preparing",
        "bytes_received": 256,
        "bytes_total": 1024,
        "progress": 0.25,
    }
    assert result["ollama://glm-ocr:q8_0"]["state"] == "failed"


def test_targets_snapshot_exposes_progress_per_model(monkeypatch):
    async def status():
        return [("edge", {"name": "Edge", "method": "ssh", "runtime_state": "ready",
                          "nfs_available": False}, set())]

    async def progress(node):
        assert node == "edge"
        return {"ollama://deepseek-ocr:3b": {
            "state": "preparing", "bytes_received": 512, "bytes_total": 2048, "progress": None,
        }}

    monkeypatch.setattr(managed_ocr, "status", status)
    monkeypatch.setattr(managed_ocr, "progress", progress)
    rows = asyncio.run(managed_ocr.targets_snapshot())
    target = rows[0]
    assert target["models"]["deepseek-ocr"] == "preparing"
    assert target["model_progress"]["deepseek-ocr"] == {
        "state": "preparing",
        "bytes_received": 512,
        "bytes_total": 2048,
        "progress": None,
    }


def test_node_aliases_use_readable_names_with_dedupe():
    records = [
        ("01M88Y1WTPKE13PBTBHRYR2NP1", {"name": "thor35", "method": "nfs"}, {"ollama://glm-ocr:q8_0"}),
        ("01OTHERNODE", {"name": "thor35", "method": "nfs"}, {"ollama://deepseek-ocr:3b"}),
        ("01NONAME", {"name": "", "method": "nfs"}, set()),
        (managed_ocr.PRIMARY, {"name": "primary", "method": "download"}, set()),
    ]
    suffixes = managed_ocr.node_suffixes(records)
    assert suffixes["01M88Y1WTPKE13PBTBHRYR2NP1"] == "thor35"
    assert suffixes["01OTHERNODE"] == "thor35-2"
    assert suffixes["01NONAME"] == "01noname"
    assert suffixes[managed_ocr.PRIMARY] == "primary"


def test_synchronize_registers_models_under_node_names(monkeypatch):
    async def status():
        return [
            ("01NODEID", {"name": "thor35", "method": "nfs"}, {"ollama://glm-ocr:q8_0"}),
        ]

    payloads = []

    async def upstreams():
        return []

    async def create(payload):
        payloads.append(payload)
        return {"id": "managed"}

    async def route(model_id, **kwargs):
        pass

    monkeypatch.setattr(managed_ocr, "status", status)
    monkeypatch.setattr(managed_ocr, "_registered", {})
    monkeypatch.setattr(managed_ocr, "_candidate", {})
    monkeypatch.setattr(managed_ocr, "_nodes", {})
    monkeypatch.setattr(managed_ocr, "get_or_create_endpoint_key", lambda: "test")
    monkeypatch.setattr(managed_ocr.scheduler_admin, "list_upstreams", upstreams)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "create_upstream", create)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "set_model_routing", route)
    asyncio.run(managed_ocr.synchronize())
    assert {m["id"] for m in payloads[0]["models"]} == {"glm-ocr--thor35"}


def test_prepare_honors_explicit_method(monkeypatch):
    calls = []
    native = "ollama://glm-ocr:q8_0"

    async def targets():
        return {
            managed_ocr.PRIMARY: {"method": "download", "runtime_state": "ready"},
            "spark": {"method": "nfs", "runtime_state": "ready", "nfs_available": True},
        }

    async def catalog(node):
        return {native: {"version": "sha256:verified"}} if node == managed_ocr.PRIMARY else {}

    async def request(method, path, payload):
        calls.append((method, path, payload))
        return {"items": []}

    monkeypatch.setattr(managed_ocr, "targets", targets)
    monkeypatch.setattr(managed_ocr, "catalog", catalog)
    monkeypatch.setattr(managed_ocr.scheduler_admin, "request", request)
    response = asyncio.run(managed_ocr.prepare("spark", "glm-ocr", "admin", "download"))
    assert response == {"state": "preparing"}
    assert calls[-1] == ("POST", "ollama-nodes/spark/transfers", {
        "source": "ollama", "model_id": "glm-ocr:q8_0", "method": "download",
    })
