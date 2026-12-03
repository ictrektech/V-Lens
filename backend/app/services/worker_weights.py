"""Push OCR weights to a branch worker over the scheduler weight channel.

The branch worker has no shared model mount: the model hub and the GGUF export
live on the main device, and the scheduler only mounts a persistent ``/data``
into backend deployments. The platform's answer (shared with Image Studio) is
the weight channel: build a manifest from the main node's export, POST it to
``/backend-deployments/{id}/transfers``, stream 1 MiB chunks, then complete.

The worker stores and verifies the files (``app/services/weight_transfers.py``)
and imports them into its local ollama runtime. No branch-to-main network path
is needed: the app talks to the scheduler, the scheduler talks to the worker.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app.config import get_settings
from app.services import scheduler_admin
from app.services.ocr_model_provision import (
    DEFAULT_WORKER_MODEL_REPO,
    local_files,
    model_hub_url,
    pick_ggufs,
    shared_root,
    submit_pull,
)

_CHUNK_BYTES = 1024 * 1024
_TRANSFER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_MODEL_ID_SAFE_RE = re.compile(r"[^a-z0-9_.-]+")

# Live push progress per deployment, read by the node overview. The scheduler
# does not expose chunk progress, so the main node records it while streaming.
_PUSH_STATE: dict[str, dict] = {}


def push_snapshot(deployment_id: str) -> dict:
    return dict(_PUSH_STATE.get(deployment_id) or {})


def _push_update(deployment_id: str, **fields) -> None:
    state = _PUSH_STATE.setdefault(deployment_id, {})
    state.update(fields)


def export_root(settings) -> Path:
    repository = (settings.ocr_model_repo or "").strip().strip("/")
    return (
        Path(settings.ocr_model_shared_root or "/modelhub")
        / "export"
        / "ms"
        / repository
        / "current"
    )


def model_id(settings) -> str:
    """Catalog-safe transfer model id (the protocol only allows lowercase)."""
    name = (settings.ocr_model_name or "paddleocr-vl").strip().lower()
    return _MODEL_ID_SAFE_RE.sub("-", name).strip("-.") or "paddleocr-vl"


def _digest_cache(settings) -> Path:
    raw = (getattr(settings, "ocr_weight_digest_cache", "") or "").strip()
    path = Path(raw or "/data/weight-digests.json")
    if not path.parent.is_dir():
        path = Path(tempfile.gettempdir()) / "v-lens-weight-digests.json"
    return path


def _load_digests(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_digests(path: Path, digests: dict) -> None:
    try:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(digests), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _digest_for(path: Path, digests: dict) -> str:
    stat = path.stat()
    key = f"{path}|{stat.st_size}|{stat.st_mtime_ns}"
    cached = digests.get(key)
    if isinstance(cached, str) and re.fullmatch(r"[0-9a-f]{64}", cached):
        return cached
    value = _sha256(path)
    digests[key] = value
    return value


def build_manifest(settings) -> tuple[dict, dict[str, Path]]:
    """Manifest for the OCR bundle plus the local file each id maps to."""
    if not (settings.ocr_model_repo or "").strip():
        raise HTTPException(status_code=409, detail="NODE_WEIGHTS_SOURCE_MISSING")
    root = export_root(settings)
    if not root.is_dir():
        raise HTTPException(status_code=409, detail="NODE_WEIGHTS_SOURCE_MISSING")
    candidates = [
        {"path": path.name, "size": path.stat().st_size}
        for path in sorted(root.glob("*.gguf"))
        if path.is_file()
    ]
    main, projector = pick_ggufs(candidates)
    if not main:
        raise HTTPException(status_code=409, detail="NODE_WEIGHTS_SOURCE_MISSING")

    digests = _load_digests(_digest_cache(settings))
    files = []
    sources: dict[str, Path] = {}
    for file_id, entry in (("model", main), ("mmproj", projector)):
        if not entry:
            continue
        path = root / str(entry["path"])
        files.append(
            {
                "file_id": file_id,
                "path": path.name,
                "size_bytes": path.stat().st_size,
                "sha256": _digest_for(path, digests),
            }
        )
        sources[file_id] = path
    _save_digests(_digest_cache(settings), digests)
    # The scheduler's transfer body only accepts "shared" or null for the
    # source; sending "copy" is a 422. Omitting it means byte transfer, which
    # is exactly what we do.
    return {"model_id": model_id(settings), "files": files}, sources


def _deployment_path(deployment_id: str, suffix: str = "") -> str:
    base = f"backend-deployments/{quote(deployment_id, safe='')}"
    return f"{base}/{suffix.lstrip('/')}" if suffix else base


async def push_weights(deployment_id: str, settings=None) -> dict:
    """Stream the export to one running worker; returns the verified receipt."""
    _push_update(
        deployment_id,
        state="pushing",
        downloaded_bytes=0,
        total_bytes=0,
        message="",
    )
    try:
        return await _push_weights(deployment_id, settings)
    except HTTPException as exc:
        _push_update(deployment_id, state="failed", message=str(exc.detail))
        raise


async def _push_weights(deployment_id: str, settings=None) -> dict:
    settings = settings or get_settings()
    if not settings.ocr_model_repo:
        settings = settings.model_copy(update={"ocr_model_repo": DEFAULT_WORKER_MODEL_REPO})
    repository = settings.ocr_model_repo
    root = shared_root(settings)
    if not local_files(root, repository):
        def queue_pull() -> bool:
            with httpx.Client(timeout=15) as client:
                return submit_pull(client, model_hub_url(settings), repository)

        try:
            accepted = await asyncio.to_thread(queue_pull)
        except httpx.HTTPError:
            accepted = False
        if not accepted:
            raise HTTPException(status_code=503, detail="NODE_WEIGHTS_SOURCE_UNAVAILABLE")
        deadline = asyncio.get_running_loop().time() + settings.v_lens_worker_model_wait_seconds
        while not local_files(root, repository):
            if asyncio.get_running_loop().time() >= deadline:
                raise HTTPException(status_code=409, detail="NODE_WEIGHTS_SOURCE_PENDING")
            await asyncio.sleep(5)
    # Hashing 1.9 GB must not block the event loop.
    manifest, sources = await asyncio.to_thread(build_manifest, settings)
    total_bytes = sum(int(file["size_bytes"]) for file in manifest["files"])
    _push_update(deployment_id, total_bytes=total_bytes)
    try:
        receipt = await scheduler_admin.request(
            "POST", _deployment_path(deployment_id, "transfers"), manifest
        )
    except HTTPException as exc:
        if exc.status_code in (403, 404, 502):
            raise HTTPException(
                status_code=503, detail="NODE_WEIGHT_CHANNEL_UNAVAILABLE"
            ) from exc
        raise

    transfer_id = str(receipt.get("transfer_id") or "")
    if not _TRANSFER_ID_RE.fullmatch(transfer_id):
        raise HTTPException(status_code=502, detail="NODE_WEIGHTS_INVALID_RECEIPT")
    rows = receipt.get("files")
    offsets = {
        str(row.get("file_id")): row.get("received_bytes")
        for row in rows or []
        if isinstance(row, dict)
    }
    done = sum(value for value in offsets.values() if type(value) is int)
    _push_update(deployment_id, downloaded_bytes=done)

    for file in manifest["files"]:
        file_id = file["file_id"]
        path = sources[file_id]
        size = int(file["size_bytes"])
        offset = offsets.get(file_id)
        if type(offset) is not int or not 0 <= offset <= size:
            raise HTTPException(status_code=502, detail="NODE_WEIGHTS_INVALID_RECEIPT")
        with path.open("rb") as stream:
            stream.seek(offset)
            while offset < size:
                chunk = stream.read(min(_CHUNK_BYTES, size - offset))
                if not chunk:
                    raise HTTPException(
                        status_code=409, detail="NODE_WEIGHTS_SOURCE_CHANGED"
                    )
                try:
                    response = await scheduler_admin.upload(
                        _deployment_path(
                            deployment_id,
                            f"transfers/{transfer_id}/files/{file_id}",
                        ),
                        chunk,
                        params={"offset": offset},
                    )
                except HTTPException as exc:
                    if exc.status_code in (403, 404, 502):
                        raise HTTPException(
                            status_code=503,
                            detail="NODE_WEIGHT_CHANNEL_UNAVAILABLE",
                        ) from exc
                    raise
                received = response.get("received_bytes")
                if (
                    type(received) is not int
                    or received < offset + len(chunk)
                    or received > size
                ):
                    raise HTTPException(
                        status_code=502, detail="NODE_WEIGHTS_INVALID_RECEIPT"
                    )
                offset = received
                stream.seek(offset)

    completed = await scheduler_admin.request(
        "POST",
        _deployment_path(deployment_id, f"transfers/{transfer_id}/complete"),
        timeout=600.0,
    )
    if completed.get("verified") is not True:
        raise HTTPException(status_code=502, detail="NODE_WEIGHTS_NOT_VERIFIED")
    return {
        "transfer_id": transfer_id,
        "model_id": completed.get("model_id") or manifest["model_id"],
        "bytes": sum(int(file["size_bytes"]) for file in manifest["files"]),
    }
