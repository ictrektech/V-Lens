"""Fleet instance layer: directory merge, cooldowns, failover classification."""

from __future__ import annotations

import httpx
import pytest

from app.services import ocr_fleet, ocr_router
from app.services.ocr_local import LocalModel


def status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://scheduler/ocr")
    return httpx.HTTPStatusError(
        f"HTTP {code}", request=request, response=httpx.Response(code, request=request)
    )


def local(alias: str, role: str = "standard") -> LocalModel:
    return LocalModel(
        model_id=alias,
        name=alias,
        role=role,
        capabilities=frozenset({"printed"}),
        vram_gb=0.0,
        scheduler_model=alias,
        ready=True,
        hot=False,
        source="local",
    )


@pytest.fixture(autouse=True)
def _clean_fleet():
    ocr_fleet.clear()
    yield
    ocr_fleet.clear()


def test_classify_failure_routes_each_error_to_its_own_path():
    assert ocr_fleet.classify_failure(status_error(401)) == "auth"
    assert ocr_fleet.classify_failure(status_error(403)) == "auth"
    assert ocr_fleet.classify_failure(status_error(404)) == "misconfigured"
    assert ocr_fleet.classify_failure(status_error(422)) == "misconfigured"
    assert ocr_fleet.classify_failure(status_error(409)) == "busy"
    assert ocr_fleet.classify_failure(status_error(503)) == "failover"
    assert ocr_fleet.classify_failure(httpx.TimeoutException("t")) == "failover"
    assert ocr_fleet.classify_failure(RuntimeError("x")) == "failover"


def test_cooldown_expires_and_doubles_backoff():
    ocr_fleet.mark_failed("manual/glm-ocr--a", "failover")
    first = ocr_fleet.cooldown_snapshot()["manual/glm-ocr--a"]["remaining_seconds"]
    ocr_fleet.mark_failed("manual/glm-ocr--a", "failover")
    second = ocr_fleet.cooldown_snapshot()["manual/glm-ocr--a"]["remaining_seconds"]
    assert second > first

    # An expired entry no longer blocks the instance.
    import time

    ocr_fleet._cooldown["manual/glm-ocr--a"] = ("busy", 1, time.monotonic() - 1)
    assert ocr_fleet.in_cooldown("manual/glm-ocr--a") is False


def test_instances_merge_local_and_node_replicas(monkeypatch):
    monkeypatch.setattr(
        ocr_fleet.ocr_local,
        "local_models",
        lambda settings: [local("manual/glm-ocr:q8_0", "standard")],
    )
    rows = [
        {"model_id": "manual/glm-ocr:q8_0--node-a", "node_name": "node-a"},
        {"model_id": "manual/deepseek-ocr:3b", "node_name": "node-b"},
    ]
    models = ocr_fleet.instances(None, rows=rows)

    by_alias = {model.scheduler_model: model for model in models}
    # The local alias keeps its local identity; the node replica of the same
    # base model is a separate instance, and roles come from the catalog.
    assert by_alias["manual/glm-ocr:q8_0"].source == "local"
    replica = by_alias["manual/glm-ocr:q8_0--node-a"]
    assert replica.source == "node" and replica.node == "node-a"
    assert replica.role == "standard" and "tables" in replica.capabilities
    deepseek = by_alias["manual/deepseek-ocr:3b"]
    assert deepseek.role == "precise" and deepseek.node == "node-b"


def test_instances_skip_cooled_down_nodes(monkeypatch):
    monkeypatch.setattr(ocr_fleet.ocr_local, "local_models", lambda settings: [])
    rows = [{"model_id": "manual/glm-ocr:q8_0--node-a", "node_name": "node-a"}]
    ocr_fleet.mark_failed("manual/glm-ocr:q8_0--node-a", "failover")
    assert ocr_fleet.instances(None, rows=rows) == []


def test_next_sibling_prefers_same_model_across_replicas(monkeypatch):
    monkeypatch.setattr(
        ocr_fleet.ocr_local,
        "local_models",
        lambda settings: [local("manual/glm-ocr:q8_0", "standard")],
    )
    rows = [
        {"model_id": "manual/glm-ocr:q8_0--node-a", "node_name": "node-a"},
        {"model_id": "manual/deepseek-ocr:3b", "node_name": "node-b"},
    ]
    sibling = ocr_fleet.next_sibling("manual/glm-ocr:q8_0--node-a", None, rows=rows)
    assert sibling == "manual/glm-ocr:q8_0"

    # A cooled-down sibling is not picked again.
    ocr_fleet.mark_failed("manual/glm-ocr:q8_0", "busy")
    monkeypatch.setattr(ocr_fleet.ocr_local, "local_models", lambda settings: [])
    assert ocr_fleet.next_sibling("manual/glm-ocr:q8_0--node-a", None, rows=rows) is None


def test_plan_reaches_node_only_role(monkeypatch):
    monkeypatch.setattr(
        ocr_fleet.ocr_local,
        "local_models",
        lambda settings: [local("manual/paddleocr-vl", "fast")],
    )
    rows = [{"model_id": "manual/deepseek-ocr:3b--node-b", "node_name": "node-b"}]
    models = ocr_fleet.instances(None, rows=rows)

    plan = ocr_router.plan(ocr_router.Task(pages=5), models)
    # Routing starts cheap: the fast tier first, then the node replica that is
    # the only precise candidate in the fleet.
    assert [model.scheduler_model for model in plan.chain] == [
        "manual/paddleocr-vl",
        "manual/deepseek-ocr:3b--node-b",
    ]
    assert plan.chain[-1].node == "node-b"
    assert "standard" in plan.missing


def test_node_without_a_known_model_is_not_a_candidate(monkeypatch):
    """A running node is not a model: unknown or empty ids must not be used."""
    monkeypatch.setattr(
        ocr_fleet.ocr_local,
        "local_models",
        lambda settings: [local("manual/paddleocr-vl", "fast")],
    )
    rows = [
        {"model_id": "", "node_name": "node-empty"},
        {"model_id": "someone/unknown-ocr", "node_name": "node-unknown"},
    ]
    models = ocr_fleet.instances(None, rows=rows)
    assert [model.scheduler_model for model in models] == ["manual/paddleocr-vl"]


def test_worker_node_runs_before_the_host_in_the_same_tier(monkeypatch):
    """Auto Plus spends node compute first and keeps the host as the fallback."""
    monkeypatch.setattr(
        ocr_fleet.ocr_local,
        "local_models",
        lambda settings: [local("manual/paddleocr-vl", "fast")],
    )
    rows = [{"model_id": "manual/paddleocr-vl--node-a", "node_name": "node-a"}]
    models = ocr_fleet.instances(None, rows=rows)

    plan = ocr_router.plan(ocr_router.Task(), models)
    assert [model.scheduler_model for model in plan.chain] == [
        "manual/paddleocr-vl--node-a",
        "manual/paddleocr-vl",
    ]

    # An empty fleet must still serve the request from the host alone.
    host_only = ocr_fleet.instances(None, rows=[])
    assert [
        model.scheduler_model
        for model in ocr_router.plan(ocr_router.Task(), host_only).chain
    ] == ["manual/paddleocr-vl"]


def test_gateway_failover_retries_one_sibling(monkeypatch):
    from app.services.ocr_service import OCRService

    service = OCRService()
    calls = []

    def request(image, settings, alias):
        calls.append(alias)
        if alias == "manual/glm-ocr:q8_0--node-a":
            raise status_error(503)
        return [["ok"]]

    monkeypatch.setattr(service, "_request_v_scheduler_ocr", request)
    monkeypatch.setattr(
        ocr_fleet,
        "instances",
        lambda settings, rows=None: [
            local("manual/glm-ocr:q8_0", "standard"),
            local("manual/glm-ocr:q8_0--node-a", "standard"),
        ],
    )

    result = service._recognize_via_fleet(None, None, "manual/glm-ocr:q8_0--node-a")
    assert result == [["ok"]]
    assert calls == ["manual/glm-ocr:q8_0--node-a", "manual/glm-ocr:q8_0"]
    assert ocr_fleet.in_cooldown("manual/glm-ocr:q8_0--node-a") is True
    assert ocr_fleet.in_cooldown("manual/glm-ocr:q8_0") is False


def test_auth_error_never_fails_over(monkeypatch):
    from app.services.ocr_service import OCRService, ocr_fleet as svc_fleet

    service = OCRService()
    calls = []

    def request(image, settings, alias):
        calls.append(alias)
        raise status_error(401)

    monkeypatch.setattr(service, "_request_v_scheduler_ocr", request)

    with pytest.raises(svc_fleet.OcrAuthError):
        service._recognize_via_fleet(None, None, "manual/glm-ocr:q8_0")
    assert calls == ["manual/glm-ocr:q8_0"]
    assert ocr_fleet.cooldown_snapshot() == {}
