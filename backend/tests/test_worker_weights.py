"""Main-node side of the weight channel: manifest and chunk push."""

import asyncio
import hashlib
from types import SimpleNamespace

import app.services.scheduler_admin as scheduler_admin
import app.services.worker_weights as worker_weights


def _settings(tmp_path, **overrides):
    base = dict(
        ocr_model_repo="megemini/PaddleOCR-VL-GGUF",
        ocr_model_name="PaddleOCR-VL",
        ocr_model_shared_root=str(tmp_path),
        ocr_weight_digest_cache=str(tmp_path / "digests.json"),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _export(tmp_path, main=b"main-weights", projector=b"vision-projector"):
    export = (
        tmp_path
        / "export"
        / "ms"
        / "megemini"
        / "PaddleOCR-VL-GGUF"
        / "current"
    )
    export.mkdir(parents=True)
    (export / "PaddleOCR-VL-GGUF.gguf").write_bytes(main)
    (export / "PaddleOCR-VL-GGUF-mmproj.gguf").write_bytes(projector)
    return export


def test_manifest_lists_the_bundle_with_digests(tmp_path):
    """Sizes and lowercase sha256 are what the worker verifies against."""
    _export(tmp_path)
    manifest, sources = worker_weights.build_manifest(_settings(tmp_path))

    assert manifest["model_id"] == "paddleocr-vl"
    assert "source" not in manifest  # omitted = byte copy on the wire
    files = {row["file_id"]: row for row in manifest["files"]}
    assert set(files) == {"model", "mmproj"}
    assert files["model"]["path"] == "PaddleOCR-VL-GGUF.gguf"
    assert files["mmproj"]["path"] == "PaddleOCR-VL-GGUF-mmproj.gguf"
    assert files["model"]["sha256"] == hashlib.sha256(b"main-weights").hexdigest()
    assert files["model"]["size_bytes"] == len(b"main-weights")
    assert sources["model"].name == "PaddleOCR-VL-GGUF.gguf"


def test_manifest_is_missing_without_an_export(tmp_path):
    try:
        worker_weights.build_manifest(_settings(tmp_path))
        raise AssertionError("missing export must fail")
    except Exception as error:  # noqa: BLE001
        assert getattr(error, "detail", "") == "NODE_WEIGHTS_SOURCE_MISSING"


def test_push_streams_every_byte_and_completes(tmp_path, monkeypatch):
    """The worker must receive exactly the file contents, in chunks."""
    _export(tmp_path)
    uploaded = {"model": bytearray(), "mmproj": bytearray()}

    async def request(method, path, payload=None, *, base=None, timeout=30.0):
        if path.endswith("/transfers"):
            return {
                "transfer_id": "a" * 64,
                "files": [
                    {"file_id": "model", "received_bytes": 0},
                    {"file_id": "mmproj", "received_bytes": 0},
                ],
            }
        assert path.endswith("/complete")
        return {"verified": True, "model_id": "paddleocr-vl"}

    async def upload(path, content, *, params=None, timeout=30.0):
        file_id = path.rsplit("/", 1)[-1]
        assert params["offset"] == len(uploaded[file_id])
        uploaded[file_id].extend(content)
        return {"received_bytes": len(uploaded[file_id])}

    monkeypatch.setattr(scheduler_admin, "request", request)
    monkeypatch.setattr(scheduler_admin, "upload", upload)

    result = asyncio.run(worker_weights.push_weights("d" * 32, _settings(tmp_path)))

    assert result["model_id"] == "paddleocr-vl"
    assert bytes(uploaded["model"]) == b"main-weights"
    assert bytes(uploaded["mmproj"]) == b"vision-projector"


def test_push_reports_a_missing_channel(tmp_path, monkeypatch):
    """An older scheduler/worker must not look like a successful push."""
    from fastapi import HTTPException

    _export(tmp_path)

    async def request(method, path, payload=None, *, base=None, timeout=30.0):
        raise HTTPException(status_code=404, detail="BACKEND_TRANSFER_NOT_FOUND")

    monkeypatch.setattr(scheduler_admin, "request", request)

    try:
        asyncio.run(worker_weights.push_weights("d" * 32, _settings(tmp_path)))
        raise AssertionError("missing channel must fail")
    except HTTPException as error:
        assert error.status_code == 503
        assert error.detail == "NODE_WEIGHT_CHANNEL_UNAVAILABLE"
