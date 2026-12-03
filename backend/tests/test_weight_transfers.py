"""Scheduler weight channel: the branch worker's receiving side."""

import hashlib
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.weight_transfers import (
    WeightFile,
    WeightManifest,
    WeightTransfers,
    transfer_routes,
)

PAYLOADS = {"model": b"main-weights", "mmproj": b"vision-projector"}


def _file(file_id: str, data: bytes, **overrides) -> WeightFile:
    return WeightFile(
        file_id=file_id,
        path=f"{file_id}.gguf",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        **overrides,
    )


def _manifest(**overrides) -> WeightManifest:
    return WeightManifest(
        model_id="paddleocr-vl",
        files=[_file(file_id, data) for file_id, data in PAYLOADS.items()],
        **overrides,
    )


def _send(store: WeightTransfers, manifest: WeightManifest) -> str:
    receipt = store.begin(manifest)
    for file in manifest.files:
        data = PAYLOADS[file.file_id]
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + 4]
            offset = store.append(receipt["transfer_id"], file.file_id, offset, chunk)[
                "received_bytes"
            ]
    return receipt["transfer_id"]


def test_transfer_round_trip_verifies_the_bundle(tmp_path):
    """A verified receipt is what lets the worker import the weights."""
    store = WeightTransfers(tmp_path)
    manifest = _manifest()
    transfer_id = _send(store, manifest)

    receipt = store.complete(transfer_id)
    assert receipt["verified"] is True
    assert receipt["model_id"] == "paddleocr-vl"

    model_id, paths = store.verified_paths(transfer_id)
    assert model_id == "paddleocr-vl"
    assert paths["model"].read_bytes() == PAYLOADS["model"]
    assert paths["mmproj"].read_bytes() == PAYLOADS["mmproj"]


def test_resend_of_received_bytes_is_idempotent(tmp_path):
    """A retried chunk must not corrupt the offset or duplicate data."""
    store = WeightTransfers(tmp_path)
    manifest = _manifest()
    receipt = store.begin(manifest)
    transfer_id = receipt["transfer_id"]

    first = PAYLOADS["model"][:4]
    assert store.append(transfer_id, "model", 0, first)["received_bytes"] == 4
    assert store.append(transfer_id, "model", 0, first)["received_bytes"] == 4

    try:
        store.append(transfer_id, "model", 0, b"evil")
        raise AssertionError("conflicting bytes at a received offset must fail")
    except Exception as error:  # noqa: BLE001 - FastAPI HTTPException
        assert getattr(error, "status_code", None) == 409


def test_checksum_mismatch_is_rejected_and_the_file_removed(tmp_path):
    """Corrupt weights must never become a model."""
    store = WeightTransfers(tmp_path)
    manifest = WeightManifest(
        model_id="paddleocr-vl",
        files=[
            WeightFile(
                file_id="model",
                path="model.gguf",
                size_bytes=len(PAYLOADS["model"]),
                sha256="0" * 64,
            )
        ],
    )
    receipt = store.begin(manifest)
    store.append(receipt["transfer_id"], "model", 0, PAYLOADS["model"])

    try:
        store.complete(receipt["transfer_id"])
        raise AssertionError("checksum mismatch must fail")
    except Exception as error:  # noqa: BLE001 - FastAPI HTTPException
        assert getattr(error, "detail", "") == "WEIGHT_CHECKSUM_MISMATCH"
    assert not (
        tmp_path / receipt["transfer_id"] / "model" / "model.gguf"
    ).exists()


def test_manifest_rejects_path_escape_and_non_gguf(tmp_path):
    """The transfer directory is the trust boundary."""
    store = WeightTransfers(tmp_path)
    for bad in (
        WeightFile(file_id="model", path="../model.gguf", size_bytes=1, sha256="0" * 64),
        WeightFile(file_id="model", path="model.bin", size_bytes=1, sha256="0" * 64),
    ):
        try:
            store.begin(WeightManifest(model_id="paddleocr-vl", files=[bad]))
            raise AssertionError(f"{bad.path} must be rejected")
        except Exception as error:  # noqa: BLE001
            assert getattr(error, "status_code", None) == 422


def test_verified_hook_runs_once(tmp_path):
    """Importing into ollama happens after verification, off the receipt path."""
    seen = {}
    done = threading.Event()

    def on_verified(model_id, paths):
        seen["model_id"] = model_id
        seen["files"] = sorted(paths)
        done.set()

    store = WeightTransfers(tmp_path, on_verified=on_verified)
    transfer_id = _send(store, _manifest())
    store.complete(transfer_id)

    assert done.wait(5), "on_verified was not called"
    assert seen == {"model_id": "paddleocr-vl", "files": ["mmproj", "model"]}


def test_routes_require_the_scheduler_channel_token(tmp_path, monkeypatch):
    monkeypatch.setenv("V_SCHEDULER_BACKEND_CHANNEL_TOKEN", "channel-token")
    app = FastAPI()
    app.include_router(transfer_routes(WeightTransfers(tmp_path)))
    client = TestClient(app)

    denied = client.post("/scheduler/transfers", json=_manifest().model_dump())
    assert denied.status_code == 401

    granted = client.post(
        "/scheduler/transfers",
        json=_manifest().model_dump(),
        headers={"Authorization": "Bearer channel-token"},
    )
    assert granted.status_code == 200
    assert granted.json()["verified"] is False
