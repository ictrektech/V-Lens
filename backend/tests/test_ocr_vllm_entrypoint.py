"""Tests for the ocr-vllm entrypoint that provisions weights from model_hub.

The entrypoint runs inside the vLLM container, so the tests load it by path
rather than importing it as application code.
"""

import importlib.util
from pathlib import Path

import pytest


def _load_entrypoint():
    candidates = (
        Path(__file__).resolve().parents[2] / "docker" / "ocr_vllm_entrypoint.py",
        Path(__file__).resolve().parents[1] / "docker" / "ocr_vllm_entrypoint.py",
    )
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(
                "ocr_vllm_entrypoint", candidate
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    pytest.skip("docker/ocr_vllm_entrypoint.py is not available in this image")


entrypoint = _load_entrypoint()

MODEL = "PaddlePaddle/PaddleOCR-VL-1.5"


class _StubResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected status {self.status_code}")


class _HubStub:
    """Fake model hub client recording every call."""

    def __init__(self, pull_response, tasks):
        self.pull_response = pull_response
        self.tasks = tasks
        self.calls = []

    def post(self, url, json=None):
        self.calls.append(("POST", url, json))
        return self.pull_response

    def get(self, url):
        self.calls.append(("GET", url, None))
        return _StubResponse(200, self.tasks)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _ForbiddenClient:
    def post(self, *args, **kwargs):
        raise AssertionError("the model hub must not be contacted")

    get = post


def _clock_and_sleep(answer_after=None, weights=None):
    state = {"now": 0.0, "sleeps": 0}

    def clock():
        return state["now"]

    def sleep(seconds):
        state["sleeps"] += 1
        state["now"] += seconds
        if answer_after is not None and state["sleeps"] == answer_after:
            if weights is not None:
                weights.parent.mkdir(parents=True, exist_ok=True)
                weights.write_bytes(b"weights")

    return state, clock, sleep


def test_existing_weights_skip_the_download(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPORT_PATH", str(tmp_path / "current"))
    export = entrypoint.export_path()
    weights = entrypoint.weights_file(export)
    weights.parent.mkdir(parents=True)
    weights.write_bytes(b"weights")

    assert entrypoint.provision(_ForbiddenClient(), "http://hub", MODEL, export) is True


def test_pull_submitted_once_then_waits_for_weights(tmp_path):
    export = tmp_path / "current"
    weights = entrypoint.weights_file(export)
    hub = _HubStub(
        _StubResponse(200, {"task_id": "task-1", "model_id": MODEL}),
        [{"model_id": f"ms://{MODEL}", "phase": "DOWNLOADING"}],
    )
    state, clock, sleep = _clock_and_sleep(answer_after=2, weights=weights)

    assert entrypoint.provision(
        hub, "http://hub", MODEL, export, timeout=600, clock=clock, sleep=sleep
    ) is True

    posts = [call for call in hub.calls if call[0] == "POST"]
    assert len(posts) == 1
    _, url, payload = posts[0]
    assert url == "http://hub/api/v1/models/pull"
    assert payload == {
        "source": "ms",
        "model_id": MODEL,
        "name": MODEL,
        "force": False,
        "files": None,
    }
    assert state["sleeps"] >= 1


def test_conflict_is_treated_as_an_active_download(tmp_path):
    export = tmp_path / "current"
    weights = entrypoint.weights_file(export)
    hub = _HubStub(_StubResponse(409, {"detail": "already pulling"}), [])

    def sleep(_seconds):
        weights.parent.mkdir(parents=True, exist_ok=True)
        weights.write_bytes(b"weights")

    assert entrypoint.provision(
        hub, "http://hub", MODEL, export, timeout=30, clock=lambda: 0.0, sleep=sleep
    ) is True

    assert [call[0] for call in hub.calls] == ["POST"]


def test_failed_modelscope_task_aborts_the_wait(tmp_path):
    export = tmp_path / "current"
    hub = _HubStub(
        _StubResponse(200, {"task_id": "task-1"}),
        [{"model_id": f"ms://{MODEL}", "phase": "FAILED", "error_msg": "boom"}],
    )
    state, clock, sleep = _clock_and_sleep()

    assert entrypoint.provision(
        hub, "http://hub", MODEL, export, timeout=600, clock=clock, sleep=sleep
    ) is False
    assert state["sleeps"] == 1


def test_failed_other_source_task_is_ignored(tmp_path):
    export = tmp_path / "current"
    hub = _HubStub(
        _StubResponse(200, {"task_id": "task-1"}),
        [{"model_id": f"hf://{MODEL}", "phase": "FAILED"}],
    )

    assert entrypoint.pull_state(hub, "http://hub", MODEL) == (0, 0)


def test_export_path_defaults_to_the_model_hub_layout(monkeypatch):
    monkeypatch.delenv("EXPORT_PATH", raising=False)
    monkeypatch.delenv("MODEL_ID", raising=False)

    assert entrypoint.export_path() == Path(
        "/modelhub/export/ms/PaddlePaddle/PaddleOCR-VL-1.5/current"
    )


def test_export_path_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPORT_PATH", str(tmp_path / "export"))

    assert entrypoint.export_path() == tmp_path / "export"


def test_serve_command_serves_the_registered_model(tmp_path, monkeypatch):
    monkeypatch.delenv("SERVED_MODEL_NAME", raising=False)

    command = entrypoint.serve_command(tmp_path)

    assert command[:2] == ["vllm", "serve"]
    assert command[command.index("--model") + 1] == str(tmp_path)
    assert command[command.index("--served-model-name") + 1] == "PaddleOCR-VL-1.5"
    assert "--trust-remote-code" in command
