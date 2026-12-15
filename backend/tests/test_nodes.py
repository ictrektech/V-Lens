from fastapi import FastAPI
from fastapi.testclient import TestClient
import asyncio
import pytest

from app.config import get_settings
from app.routers import health, nodes
from app.services import scheduler_admin

DEPLOYMENT_ID = "abcdef0123456789abcdef0123456789"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("VOS_MODE", "false")
    monkeypatch.setenv("V_SCHEDULER_BASE_URL", "http://scheduler:8080/v1")
    monkeypatch.setenv("V_LENS_WORKER_IMAGE", "registry/v-lens:gpu")
    monkeypatch.setenv("V_LENS_WORKER_ENDPOINT_KEY", "secret")
    # Pin the OCR catalog values so a developer shell or a running container
    # that exported the production overrides cannot change the expectations.
    monkeypatch.setenv("V_SCHEDULER_OCR_MODEL", "manual/paddleocr-vl")
    monkeypatch.setenv("V_SCHEDULER_OCR_UPSTREAM_URL", "http://v-scheduler-ollama:11434/v1")
    monkeypatch.setenv("V_SCHEDULER_OCR_PROTOCOL", "openai")
    for key in (
        "V_SCHEDULER_OCR_OVERRIDE_MODEL",
        "V_LENS_OCR_DEPLOYMENT_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    # Selection writes the env file so it survives restarts; tests must not
    # touch the developer's real .env.
    from app.routers import settings as settings_router

    monkeypatch.setattr(settings_router, "_update_env_file", lambda updates: None)
    get_settings.cache_clear()
    app = FastAPI()
    app.include_router(nodes.router)
    app.include_router(health.router, prefix="/api")
    yield TestClient(app)
    get_settings.cache_clear()


def _deployment(endpoint="10.0.0.5:18080"):
    return {
        "id": DEPLOYMENT_ID,
        "app_id": "com.ictrek.v-lens",
        "state": "running",
        "target_kind": "ssh",
        "target_id": "node-1",
        "profile": "arm-cuda",
        "image": "registry/v-lens:gpu",
        "endpoint": endpoint,
        "config": {"mode": "v-lens-worker-v1", "profile": "arm-cuda"},
    }


def test_overview_exposes_targets_and_running_deployments(client, monkeypatch):
    async def list_nodes():
        return {
            "items": [{"id": "node-1", "name": "Edge A", "profile": "arm-cuda"}],
            "cluster_nodes": [],
        }

    async def access(_app_id):
        return {
            "targets": [{"kind": "ssh", "id": "node-1", "profile": "arm-cuda"}],
            "repositories": [],
        }

    async def deployments():
        return {"items": [_deployment()]}

    async def upstreams():
        return []

    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "deployment_access", access)
    monkeypatch.setattr(scheduler_admin, "list_deployments", deployments)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)

    response = client.get("/api/nodes/overview")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is True
    assert body["targets"][0]["node_id"] == "node-1"
    assert body["deployments"][0]["upstream_ready"] is False
    assert body["deployments"][0]["ocr_active"] is False


def test_overview_marks_the_selected_node(client, monkeypatch):
    """The selected node's own model id marks it active; others stay inactive."""
    monkeypatch.setenv(
        "V_SCHEDULER_OCR_OVERRIDE_MODEL", "manual/paddleocr-vl-Edge-A"
    )
    get_settings.cache_clear()

    async def list_nodes():
        return {
            "items": [
                {"id": "node-1", "name": "Edge A", "profile": "arm-cuda"},
                {"id": "node-2", "name": "Edge B", "profile": "arm-cuda"},
            ],
            "cluster_nodes": [],
        }

    async def access(_app_id):
        return {"targets": [], "repositories": []}

    async def deployments():
        return {
            "items": [
                _deployment("10.0.0.5:18080"),
                {
                    **_deployment("10.0.0.6:18080"),
                    "id": "other",
                    "target_id": "node-2",
                },
            ]
        }

    async def upstreams():
        return [
            {
                "id": "up-1",
                "name": "v-lens-ocr-Edge-A",
                "protocol": "openai",
                "base_url": "http://10.0.0.5:18080/v1",
            }
        ]

    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "deployment_access", access)
    monkeypatch.setattr(scheduler_admin, "list_deployments", deployments)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)

    body = client.get("/api/nodes/overview").json()
    active = [row for row in body["deployments"] if row["ocr_active"]]
    assert [row["id"] for row in active] == [DEPLOYMENT_ID]
    assert active[0]["model_id"] == "manual/paddleocr-vl-Edge-A"


def test_overview_folds_history_into_one_row_per_node(client, monkeypatch):
    """Several deployment records for one node merge into a single row."""
    async def list_nodes():
        return {
            "items": [
                {"id": "node-1", "name": "Edge A", "profile": "arm-cuda"},
                {"id": "node-2", "name": "Edge B", "profile": "arm-cuda"},
            ],
            "cluster_nodes": [],
        }

    async def access(_app_id):
        return {
            "targets": [{"kind": "ssh", "id": "node-1", "profile": "arm-cuda"}],
            "repositories": [],
        }

    async def deployments():
        removed = {
            **_deployment("10.0.0.9:18080"),
            "id": "old-record",
            "state": "removed",
        }
        orphan = {
            **_deployment("10.0.0.8:18080"),
            "id": "orphan",
            "target_id": "gone-node",
            "state": "stopped",
        }
        return {"items": [removed, _deployment(), orphan]}

    async def upstreams():
        return []

    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "deployment_access", access)
    monkeypatch.setattr(scheduler_admin, "list_deployments", deployments)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)

    body = client.get("/api/nodes/overview").json()
    rows = {row["node_id"]: row for row in body["nodes"]}

    node1 = rows["node-1"]
    assert node1["deployment"]["id"] == DEPLOYMENT_ID  # running beats removed
    assert node1["history_count"] == 2
    assert node1["deployable"] is True

    node2 = rows["node-2"]
    assert node2["deployment"] is None
    assert node2["history_count"] == 0
    assert node2["deployable"] is False
    assert node2["image"] == "registry/v-lens:gpu"

    gone = rows["gone-node"]
    assert gone["deployment"]["id"] == "orphan"
    assert gone["deployable"] is False


def test_available_lists_registered_running_workers_for_users(client, monkeypatch):
    """The user-level endpoint exposes registered and reachable workers."""
    async def list_nodes():
        return {
            "items": [{"id": "node-1", "name": "Edge A", "profile": "arm-cuda"}],
            "cluster_nodes": [],
        }

    async def access(_app_id):
        return {"targets": [], "repositories": []}

    async def deployments():
        return {
            "items": [
                _deployment("10.0.0.5:18080"),
                {**_deployment(), "id": "other-1", "target_id": "other"},
                {**_deployment(), "id": "stopped-1", "state": "stopped"},
            ]
        }

    async def upstreams():
        return [{"id": "up-1", "name": "v-lens-ocr-Edge-A", "protocol": "openai"}]

    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "deployment_access", access)
    monkeypatch.setattr(scheduler_admin, "list_deployments", deployments)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)

    body = client.get("/api/nodes/available")
    assert body.status_code == 200
    rows = body.json()["nodes"]
    assert [row["model_id"] for row in rows] == ["manual/paddleocr-vl-Edge-A"]
    assert rows[0]["node_name"] == "Edge A"
    assert "endpoint" not in rows[0] and "base_url" not in rows[0]


def test_ensure_running_ocr_node_rejects_unknown_model(client, monkeypatch):
    """Selecting a node that is not running must fail with 409."""
    import asyncio

    async def overview():
        return nodes.NodesOverview(
            configured=True,
            deployments=[
                nodes.NodeDeployment(
                    id="d1",
                    state="running",
                    target_kind="ssh",
                    target_id="node-1",
                    node_name="Edge A",
                    profile="arm-cuda",
                    image="registry/v-lens:gpu",
                    endpoint="10.0.0.5:18080",
                    upstream_ready=True,
                    model_id="manual/paddleocr-vl-Edge-A",
                )
            ],
        )

    monkeypatch.setattr(nodes, "_build_overview", overview)

    node = asyncio.run(nodes.ensure_running_ocr_node("manual/paddleocr-vl-Edge-A"))
    assert node == {"model_id": "manual/paddleocr-vl-Edge-A", "node_name": "Edge A"}

    with pytest.raises(Exception) as exc:
        asyncio.run(nodes.ensure_running_ocr_node("manual/missing"))
    assert getattr(exc.value, "status_code", None) == 409


def test_ocr_options_include_running_workers(client, monkeypatch):
    async def overview():
        return nodes.NodesOverview(
            configured=True,
            worker_image="registry/v-lens:gpu",
            deployments=[
                nodes.NodeDeployment(
                    id="ready",
                    state="running",
                    target_kind="ssh",
                    target_id="node-1",
                    node_name="Edge A",
                    profile="arm-cuda",
                    image="registry/v-lens:gpu",
                    endpoint="10.0.0.5:18080",
                ),
                nodes.NodeDeployment(
                    id="stopped",
                    state="stopped",
                    target_kind="ssh",
                    target_id="node-2",
                    node_name="Edge B",
                    profile="arm-cuda",
                    image="registry/v-lens:gpu",
                    upstream_ready=False,
                ),
            ],
        )

    monkeypatch.setattr(nodes, "_build_overview", overview)
    response = client.get("/api/nodes/ocr-options")
    assert response.status_code == 200
    body = response.json()
    assert [row["deployment_id"] for row in body["options"]] == ["ready"]
    assert {row["model_id"] for row in body["options"]} == {
        "manual/paddleocr-vl-Edge-A"
    }


def test_stop_selected_worker_removes_its_upstream(client, monkeypatch):
    """Stopping the selected node removes its model and clears the selection."""
    monkeypatch.setenv("V_LENS_OCR_DEPLOYMENT_ID", DEPLOYMENT_ID)
    get_settings.cache_clear()

    deleted = []

    async def get_deployment(_deployment_id):
        return _deployment()

    async def list_nodes():
        return {
            "items": [{"id": "node-1", "name": "192", "profile": "arm-cuda"}],
            "cluster_nodes": [],
        }

    async def change(_deployment_id, action):
        assert action == "stop"
        return {"id": DEPLOYMENT_ID, "state": "stopping"}

    async def upstreams():
        return [{"id": "up-1", "name": "v-lens-ocr-192", "protocol": "openai"}]

    async def remove(upstream_id):
        deleted.append(upstream_id)
        return {}

    monkeypatch.setattr(scheduler_admin, "get_deployment", get_deployment)
    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "change_deployment", change)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)
    monkeypatch.setattr(scheduler_admin, "delete_upstream", remove)

    response = client.post(f"/api/nodes/deployments/{DEPLOYMENT_ID}/stop")
    assert response.status_code == 200
    assert response.json()["state"] == "stopping"
    assert deleted == ["up-1"]


def test_register_creates_a_per_node_model(client, monkeypatch):
    """Each worker gets its own upstream and model id, named after the node."""
    created = {}

    async def get_deployment(_deployment_id):
        return _deployment()

    async def list_nodes():
        return {
            "items": [{"id": "node-1", "name": "192", "profile": "arm-cuda"}],
            "cluster_nodes": [],
        }

    async def healthy(_endpoint):
        return {"status": "ok", "model_ready": True}

    async def upstreams():
        return []

    async def create_upstream(payload):
        created.update(payload)
        return {"id": "up-1"}

    async def routing(model_id, direct=True):
        assert model_id == "up-1/paddleocr-vl-192"
        assert direct is True
        return {}

    monkeypatch.setattr(scheduler_admin, "get_deployment", get_deployment)
    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)
    monkeypatch.setattr(scheduler_admin, "create_upstream", create_upstream)
    monkeypatch.setattr(scheduler_admin, "set_model_routing", routing)
    monkeypatch.setattr(nodes, "_check_health", healthy)

    response = client.post(f"/api/nodes/deployments/{DEPLOYMENT_ID}/register")
    assert response.status_code == 200
    body = response.json()
    assert body["upstream_id"] == "up-1"
    assert body["upstream_name"] == "v-lens-ocr-192"
    assert body["deployment_id"] == DEPLOYMENT_ID
    assert body["model_id"] == "manual/paddleocr-vl-192"
    assert created["protocol"] == "openai"
    assert created["base_url"] == "http://10.0.0.5:18080/v1"
    assert created["api_key"] == "secret"
    assert created["models"][0]["id"] == "paddleocr-vl-192"
    assert not get_settings().v_lens_ocr_deployment_id

    selection = client.put("/api/nodes/ocr-selection", json={"deployment_id": DEPLOYMENT_ID})
    assert selection.status_code == 200
    assert get_settings().v_lens_ocr_deployment_id == DEPLOYMENT_ID

    primary = client.put("/api/nodes/ocr-selection", json={"deployment_id": ""})
    assert primary.status_code == 200
    assert primary.json() == {"deployment_id": "", "model_id": "manual/paddleocr-vl"}
    assert not get_settings().v_lens_ocr_deployment_id


def test_selecting_a_worker_requires_a_ready_model(client, monkeypatch):
    async def get_deployment(_deployment_id):
        return _deployment()

    async def list_nodes():
        return {"items": [], "cluster_nodes": []}

    async def unhealthy(_endpoint):
        return {"status": "ok", "model_ready": False}

    monkeypatch.setattr(scheduler_admin, "get_deployment", get_deployment)
    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(nodes, "_check_health", unhealthy)

    response = client.put(
        "/api/nodes/ocr-selection", json={"deployment_id": DEPLOYMENT_ID}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "NODE_MODEL_NOT_READY"


def test_register_pushes_weights_when_the_worker_has_none(client, monkeypatch):
    """First registration must supply the model, not just register the URL.

    A branch worker has no shared model mount, so registering without pushing
    would create an upstream that answers 404 for every OCR request.
    """
    calls = {"health": 0, "pushed": 0}

    async def get_deployment(_deployment_id):
        return _deployment()

    async def list_nodes():
        return {
            "items": [{"id": "node-1", "name": "192", "profile": "arm-cuda"}],
            "cluster_nodes": [],
        }

    async def health(_endpoint):
        calls["health"] += 1
        return {"status": "ok", "model_ready": calls["health"] > 3}

    async def push(deployment_id, settings=None):
        assert deployment_id == DEPLOYMENT_ID
        calls["pushed"] += 1
        return {"pushed": True, "bytes": 1900}

    async def upstreams():
        return []

    async def create_upstream(_payload):
        return {"id": "up-1"}

    async def routing(_model_id, direct=True):
        return {}

    monkeypatch.setattr(scheduler_admin, "get_deployment", get_deployment)
    monkeypatch.setattr(scheduler_admin, "list_nodes", list_nodes)
    monkeypatch.setattr(scheduler_admin, "list_upstreams", upstreams)
    monkeypatch.setattr(scheduler_admin, "create_upstream", create_upstream)
    monkeypatch.setattr(scheduler_admin, "set_model_routing", routing)
    monkeypatch.setattr(nodes, "_check_health", health)
    monkeypatch.setattr(nodes.worker_weights, "push_weights", push)

    response = client.post(f"/api/nodes/deployments/{DEPLOYMENT_ID}/register")

    assert response.status_code == 200
    assert calls["pushed"] == 1


def test_catalog_auto_registers_ready_worker_without_selecting_it(client, monkeypatch):
    row = nodes.NodeDeployment(
        id=DEPLOYMENT_ID,
        state="running",
        target_kind="ssh",
        target_id="node-1",
        profile="arm-cuda",
        image="registry/v-lens-ocr-worker:arm",
        endpoint="http://10.0.0.5:18080",
    )
    attempted = []

    async def overview():
        return nodes.NodesOverview(configured=True, deployments=[row])

    async def register(deployment_id):
        attempted.append(deployment_id)
        row.upstream_ready = True
        return {"id": "up-1"}

    async def stop_polling(_seconds):
        if len(attempted) == 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(nodes, "_build_overview", overview)
    monkeypatch.setattr(nodes, "_register_running_worker", register)
    monkeypatch.setattr(nodes.asyncio, "sleep", stop_polling)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(nodes.reconcile_worker_catalog())
    assert attempted == [DEPLOYMENT_ID]
    assert not get_settings().v_lens_ocr_deployment_id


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
