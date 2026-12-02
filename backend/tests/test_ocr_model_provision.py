"""Startup provisioning of the OCR model into the platform ollama runtime."""

import hashlib
from types import SimpleNamespace

import app.services.ocr_model_provision as provisioner


class _Response:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f"unexpected status {self.status_code}")


class _Client:
    """Scripted httpx stand-in; records every call for assertions."""

    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(("GET", url, params))
        return self._handler("GET", url, params, None)

    def head(self, url, **kwargs):
        self.calls.append(("HEAD", url, None))
        return self._handler("HEAD", url, None, None)

    def post(self, url, json=None, content=None, **kwargs):
        self.calls.append(("POST", url, json if json is not None else content))
        return self._handler("POST", url, None, json)


def _settings(root, **overrides):
    base = dict(
        ocr_ollama_api_url="http://ollama:11434",
        ocr_model_hub_url="http://hub:6005",
        ocr_model_repo="megemini/PaddleOCR-VL-GGUF",
        ocr_model_name="paddleocr-vl",
        ocr_model_shared_root=str(root),
        ocr_model_pull_timeout_seconds=60,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _export(tmp_path, main=b"main-weights", projector=b"vision-projector"):
    """Lay out an export the way the model hub does."""
    export = tmp_path / "export" / "ms" / "megemini" / "PaddleOCR-VL-GGUF" / "current"
    export.mkdir(parents=True)
    (export / "PaddleOCR-VL-GGUF.gguf").write_bytes(main)
    (export / "PaddleOCR-VL-GGUF-mmproj.gguf").write_bytes(projector)
    return export


def _digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def test_pick_ggufs_separates_projector_from_weights():
    """The projector is chosen by name, the main model as the largest rest.

    A repository can hold extra quants; picking by size instead of by name is
    what keeps the larger transcription weights from being mistaken for the
    vision projector, which would produce a model that cannot see images.
    """
    files = [
        {"path": "PaddleOCR-VL-GGUF-mmproj.gguf", "size": 841},
        {"path": "PaddleOCR-VL-GGUF.gguf", "size": 893},
        {"path": "PaddleOCR-VL-GGUF-q4.gguf", "size": 400},
        {"path": "README.md", "size": 2},
    ]
    main, projector = provisioner.pick_ggufs(files)
    assert main["path"] == "PaddleOCR-VL-GGUF.gguf"
    assert projector["path"] == "PaddleOCR-VL-GGUF-mmproj.gguf"


def test_pick_ggufs_handles_missing_projector():
    main, projector = provisioner.pick_ggufs([{"path": "only.gguf", "size": 10}])
    assert main["path"] == "only.gguf"
    assert projector is None


def test_file_digest_is_the_blob_reference():
    """ollama only accepts sha256 digests, never a filesystem path."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as raw:
        target = Path(raw) / "x.gguf"
        target.write_bytes(b"weights")
        assert provisioner.file_digest(target) == _digest(b"weights")


def test_provision_skips_when_ollama_already_has_the_model():
    """Restarts must not re-download or re-upload 1.9 GB of weights."""
    calls = []

    def handler(method, url, params, body):
        calls.append((method, url))
        return _Response({"models": [{"name": "paddleocr-vl:latest"}]})

    client = _Client(handler)
    assert provisioner.provision(client, _settings("/nonexistent")) is True
    assert [method for method, _ in calls] == ["GET"]
    assert "api/tags" in calls[0][1]


def test_provision_uploads_blobs_then_creates_the_model(tmp_path, monkeypatch):
    """The happy path: pull, wait for the export, upload, create.

    ollama rejects absolute paths in ``files``, so every layer must be handed
    over as a blob digest — this test pins that contract.
    """
    _export(tmp_path)
    # Force the hub path; the shared-mount fast path is covered separately.
    monkeypatch.setattr(provisioner, "local_files", lambda root, repository: [])
    state = {"files_calls": 0}

    def handler(method, url, params, body):
        if method == "GET" and url.endswith("/api/tags"):
            return _Response({"models": []})
        if method == "POST" and url.endswith("/api/v1/models/pull"):
            return _Response({"task_id": "t1"})
        if method == "GET" and url.endswith("/api/v1/tasks"):
            return _Response([])
        if method == "GET" and url.endswith("/api/v1/models/files"):
            state["files_calls"] += 1
            if state["files_calls"] == 1:
                return _Response({"files": []})
            return _Response(
                {
                    "files": [
                        {"path": "PaddleOCR-VL-GGUF.gguf", "size": 893},
                        {"path": "PaddleOCR-VL-GGUF-mmproj.gguf", "size": 841},
                    ]
                }
            )
        if method == "HEAD" and "/api/blobs/" in url:
            return _Response(status_code=404)
        if method == "POST" and "/api/blobs/" in url:
            return _Response(status_code=201)
        if method == "POST" and url.endswith("/api/create"):
            state["create"] = body
            return _Response({"status": "success"})
        raise AssertionError(f"unexpected {method} {url}")

    clock = _Clock()
    client = _Client(handler)
    assert (
        provisioner.provision(client, _settings(tmp_path), interval=10, clock=clock, sleep=clock.sleep)
        is True
    )

    create = state["create"]
    assert create["model"] == "paddleocr-vl"
    assert create["files"] == {
        "PaddleOCR-VL-GGUF.gguf": _digest(b"main-weights"),
        "PaddleOCR-VL-GGUF-mmproj.gguf": _digest(b"vision-projector"),
    }
    assert state["files_calls"] == 2


def test_provision_reuses_an_existing_blob(tmp_path):
    """A device that already uploaded the weights must not send them again."""
    _export(tmp_path)
    uploads = []

    def handler(method, url, params, body):
        if method == "GET" and url.endswith("/api/tags"):
            return _Response({"models": []})
        if method == "POST" and url.endswith("/api/v1/models/pull"):
            return _Response({}, status_code=409, text="already pulling")
        if method == "GET" and url.endswith("/api/v1/tasks"):
            return _Response([])
        if method == "GET" and url.endswith("/api/v1/models/files"):
            return _Response({"files": [{"path": "PaddleOCR-VL-GGUF.gguf", "size": 893}]})
        if method == "HEAD" and "/api/blobs/" in url:
            return _Response(status_code=200)
        if method == "POST" and "/api/blobs/" in url:
            uploads.append(url)
            return _Response(status_code=201)
        if method == "POST" and url.endswith("/api/create"):
            return _Response({"status": "success"})
        raise AssertionError(f"unexpected {method} {url}")

    clock = _Clock()
    client = _Client(handler)
    assert (
        provisioner.provision(client, _settings(tmp_path), interval=10, clock=clock, sleep=clock.sleep)
        is True
    )
    assert uploads == []


def test_provision_retries_after_a_failed_create(tmp_path):
    _export(tmp_path)
    state = {"create_calls": 0}

    def handler(method, url, params, body):
        if method == "GET" and url.endswith("/api/tags"):
            return _Response({"models": []})
        if method == "POST" and url.endswith("/api/v1/models/pull"):
            return _Response({})
        if method == "GET" and url.endswith("/api/v1/tasks"):
            return _Response([])
        if method == "GET" and url.endswith("/api/v1/models/files"):
            return _Response({"files": [{"path": "PaddleOCR-VL-GGUF.gguf", "size": 893}]})
        if method == "HEAD" and "/api/blobs/" in url:
            return _Response(status_code=200)
        if method == "POST" and url.endswith("/api/create"):
            state["create_calls"] += 1
            if state["create_calls"] == 1:
                return _Response({"error": "boom"}, status_code=500, text="boom")
            return _Response({"status": "success"})
        raise AssertionError(f"unexpected {method} {url}")

    clock = _Clock()
    client = _Client(handler)
    assert (
        provisioner.provision(client, _settings(tmp_path), interval=10, clock=clock, sleep=clock.sleep)
        is True
    )
    assert state["create_calls"] == 2


def test_provision_gives_up_at_the_deadline(tmp_path):
    def handler(method, url, params, body):
        if method == "GET" and url.endswith("/api/tags"):
            return _Response({"models": []})
        if method == "POST" and url.endswith("/api/v1/models/pull"):
            return _Response({})
        if method == "GET" and url.endswith("/api/v1/tasks"):
            return _Response([])
        if method == "GET" and url.endswith("/api/v1/models/files"):
            return _Response({"files": []})
        raise AssertionError(f"unexpected {method} {url}")

    clock = _Clock()
    client = _Client(handler)
    assert (
        provisioner.provision(client, _settings(tmp_path), interval=10, clock=clock, sleep=clock.sleep)
        is False
    )


def test_provision_is_off_without_a_repository(tmp_path):
    """CPU profiles ship no GGUF repository, so the app must not try."""
    client = _Client(lambda *args: (_ for _ in ()).throw(AssertionError("no calls expected")))
    assert provisioner.provision(client, _settings(tmp_path, ocr_model_repo="")) is False
    assert provisioner.snapshot()["state"] == "disabled"


def test_task_progress_reads_the_hub_byte_fields():
    """The banner's numbers come from the hub's bytes_received/bytes_total."""
    rows = [
        {"model_id": "ms://another/repo", "bytes_received": 1, "bytes_total": 2},
        {
            "model_id": "ms://megemini/PaddleOCR-VL-GGUF",
            "bytes_received": 700,
            "bytes_total": 1800,
        },
    ]
    client = _Client(lambda method, url, params, body: _Response(rows))

    assert provisioner.task_progress(
        client, "http://hub", "megemini/PaddleOCR-VL-GGUF"
    ) == (700, 1800)


def test_snapshot_exposes_progress_until_ready(tmp_path):
    """The first login must be able to say how far the download got.

    Bytes come from the model hub task list, so the banner shows real progress
    instead of an open-ended spinner.
    """
    _export(tmp_path)

    def handler(method, url, params, body):
        if method == "GET" and url.endswith("/api/tags"):
            return _Response({"models": []})
        if method == "POST" and url.endswith("/api/v1/models/pull"):
            return _Response({})
        if method == "GET" and url.endswith("/api/v1/tasks"):
            return _Response(
                [
                    {
                        "model_id": "ms://megemini/PaddleOCR-VL-GGUF",
                        "phase": "DOWNLOADING",
                        # The hub's real field names, not downloaded_bytes.
                        "bytes_received": 500,
                        "bytes_total": 1000,
                    }
                ]
            )
        if method == "GET" and url.endswith("/api/v1/models/files"):
            return _Response({"files": [{"path": "PaddleOCR-VL-GGUF.gguf", "size": 893}]})
        if method == "HEAD" and "/api/blobs/" in url:
            return _Response(status_code=200)
        if method == "POST" and url.endswith("/api/create"):
            return _Response({"status": "success"})
        raise AssertionError(f"unexpected {method} {url}")

    clock = _Clock()
    client = _Client(handler)
    assert (
        provisioner.provision(client, _settings(tmp_path), interval=10, clock=clock, sleep=clock.sleep)
        is True
    )
    snapshot = provisioner.snapshot()
    assert snapshot["state"] == "ready"
    assert snapshot["repository"] == "megemini/PaddleOCR-VL-GGUF"
    assert snapshot["model"] == "paddleocr-vl"
