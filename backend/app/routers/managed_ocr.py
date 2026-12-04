"""Prepare OCR weights and expose models served by Scheduler-managed Ollama."""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_admin
from app.config import get_settings
from app.services import scheduler_admin
from app.services.ocr_catalog import MODELS
from app.services.ocr_endpoint import get_or_create_endpoint_key

router = APIRouter()
GROUP = "v-lens-managed-ocr"
PRIMARY = "primary"
OCR_CONTEXT = 4096
NODE_ID = re.compile(r"[a-zA-Z0-9_.-]{1,96}")
_pending: dict[tuple[str, str], asyncio.Task] = {}
_errors: set[tuple[str, str]] = set()
_registered: dict[str, tuple[str, str]] = {}
_candidate: dict[str, tuple[str, str]] = {}
_nodes: dict[str, str] = {}
logger = logging.getLogger(__name__)


def weight_method(node: dict, runtime: dict) -> str:
    if node.get("app_model_hub_local") is True or runtime.get("placement") == "existing":
        return "download"
    return "nfs" if node.get("app_model_hub_nfs") is True else "ssh"


def node_path(node_id: str, suffix: str) -> str:
    return f"ollama-nodes/{quote(node_id, safe='')}/{suffix}"


def alias(model_id: str, node_id: str) -> str:
    return f"{model_id}--{node_id}"


async def primary_hub(method: str, path: str, payload: dict | None = None):
    base = get_settings().ocr_model_hub_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.request(method, f"{base}/api/v1/{path}", json=payload)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "PRIMARY_MODEL_HUB_UNAVAILABLE") from None


async def targets() -> dict[str, dict]:
    runtime, inventory = await asyncio.gather(
        scheduler_admin.request("GET", "ollama-nodes"),
        scheduler_admin.list_nodes(),
    )
    nodes = {row["id"]: row for row in inventory.get("items", []) if isinstance(row, dict) and row.get("id")}
    result = {PRIMARY: {"name": "primary", "profile": "", "method": "download"}}
    for row in runtime.get("items", []):
        node_id = str(row.get("node_id") or "")
        if (NODE_ID.fullmatch(node_id) and node_id != PRIMARY and node_id in nodes
                and row.get("state") == "ready" and not row.get("last_error")):
            result[node_id] = {
                "name": row.get("name") or node_id,
                "profile": row.get("profile") or "",
                "method": weight_method(nodes[node_id], row),
            }
    return result


async def installed(node_id: str) -> set[str]:
    rows = (
        await primary_hub("GET", "models")
        if node_id == PRIMARY
        else await scheduler_admin.request("GET", node_path(node_id, "models"))
    )
    if not isinstance(rows, list):
        raise HTTPException(503, "SCHEDULER_INVALID_RESPONSE")
    # Model Hub's listing also contains records from the read-only NFS catalog.
    # A transfer with method=nfs materializes those in the target Ollama store.
    return {
        row["model_id"] for row in rows
        if isinstance(row, dict) and row.get("model_id") and row.get("shared_read_only") is not True
    }


async def status():
    rows = await targets()
    exports = await asyncio.gather(*(installed(node) for node in rows), return_exceptions=True)
    return [(node, target, exported) for (node, target), exported in zip(rows.items(), exports)]


async def progress(node_id: str) -> dict[str, str]:
    if node_id == PRIMARY:
        rows = await primary_hub("GET", "tasks")
        states = {"PENDING": "preparing", "DOWNLOADING": "preparing", "VERIFYING": "preparing", "FAILED": "failed"}
    else:
        response = await scheduler_admin.request("GET", node_path(node_id, "transfers"))
        rows = response.get("items", [])
        states = {"queued": "preparing", "running": "preparing", "failed": "failed"}
    result = {}
    for row in rows:
        if row.get("phase", row.get("state")) in states:
            result.setdefault(row.get("model_id"), states[row.get("phase", row.get("state"))])
    return result


async def request_primary(model: str) -> None:
    if f"ollama://{model}" not in await installed(PRIMARY):
        await primary_hub("POST", "models/pull", {"source": "ollama", "model_id": model})


async def transfer_after_primary(node_id: str, model: str, method: str) -> None:
    await request_primary(model)
    deadline = asyncio.get_running_loop().time() + 7200
    while f"ollama://{model}" not in await installed(PRIMARY):
        if asyncio.get_running_loop().time() >= deadline:
            raise HTTPException(409, "PRIMARY_WEIGHTS_NOT_READY")
        await asyncio.sleep(15)
    await scheduler_admin.request("POST", node_path(node_id, "transfers"), {
        "source": "ollama", "model_id": model, "method": method,
    })


@router.get("/api/ocr/managed/targets")
async def managed_targets(_: str = Depends(require_admin)):
    records = await status()
    jobs = await asyncio.gather(*(progress(node) for node, _, _ in records), return_exceptions=True)
    return {"targets": [
        {
            "id": node, **target,
            "models": {
                model_id: ("ready" if f"ollama://{model}" in exported else "failed"
                           if (node, model_id) in _errors else "preparing"
                           if (node, model_id) in _pending else
                           job.get(f"ollama://{model}", "missing") if isinstance(job, dict) else "missing")
                for model_id, (_, model, _) in MODELS.items()
            } if isinstance(exported, set) else {},
        }
        for (node, target, exported), job in zip(records, jobs)
    ]}


@router.post("/api/ocr/managed/{node_id}/{model_id}/prepare", status_code=202)
async def prepare(node_id: str, model_id: str, _: str = Depends(require_admin)):
    target = (await targets()).get(node_id)
    if target is None or model_id not in MODELS:
        raise HTTPException(404, "OCR_MANAGED_TARGET_NOT_FOUND")
    model = MODELS[model_id][1]
    if f"ollama://{model}" in await installed(node_id):
        return {"state": "ready"}
    method = target["method"]
    key = (node_id, model_id)
    if node_id == PRIMARY:
        await request_primary(model)
    elif method == "download":
        await scheduler_admin.request("POST", node_path(node_id, "transfers"), {
            "source": "ollama", "model_id": model, "method": "download",
        })
    elif key not in _pending:
        async def follow():
            _errors.discard(key)
            try:
                await transfer_after_primary(node_id, model, method)
            except (HTTPException, httpx.HTTPError):
                _errors.add(key)
            finally:
                _pending.pop(key, None)
        _pending[key] = asyncio.create_task(follow())
    return {"state": "preparing"}


async def synchronize() -> None:
    records = await status()
    # Retain the last registration on a transient Model Hub error.
    if any(not isinstance(exported, set) for _, _, exported in records):
        return
    ready = {
        alias(model_id, node): (node, model_id)
        for node, _, exported in records
        for model_id, (_, model, _) in MODELS.items()
        if f"ollama://{model}" in exported
    }
    existing = next((row for row in await scheduler_admin.list_upstreams() if row.get("name") == GROUP), None)
    if ready != _registered or bool(ready) != bool(existing):
        _candidate.clear()
        _candidate.update(ready)
        if not ready:
            if existing:
                await scheduler_admin.delete_upstream(existing["id"])
        else:
            payload = {
                "name": GROUP, "protocol": "openai",
                "base_url": "http://v-lens:18080/ocr-managed/v1",
                "api_key": get_or_create_endpoint_key(),
                "models": [
                    {"id": model, "capabilities": ["ocr", "vision"], "endpoints": ["ocr", "chat_completions"]}
                    for model in ready
                ],
            }
            if existing:
                upstream = await scheduler_admin.update_upstream(existing["id"], payload)
            else:
                upstream = await scheduler_admin.create_upstream(payload)
            for model in ready:
                await scheduler_admin.set_model_routing(f"{upstream['id']}/{model}", direct=True)
        _registered.clear()
        _registered.update(ready)
    _nodes.clear()
    _nodes.update((node, target["name"]) for node, target, _ in records)


def available() -> list[dict]:
    return [
        {"model_id": f"manual/{key}", "node_name": f"{_nodes.get(node, node)} · {MODELS[model][0]}", "profile": ""}
        for key, (node, model) in _registered.items()
    ]


async def reconcile() -> None:
    try:
        while True:
            try:
                await synchronize()
            except (HTTPException, httpx.HTTPError, KeyError) as exc:
                logger.warning("Managed OCR catalog is currently unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(15)
    finally:
        for task in list(_pending.values()):
            task.cancel()


def _check_gateway(request: Request) -> None:
    expected = f"Bearer {get_or_create_endpoint_key()}".encode()
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
        raise HTTPException(401, "OCR_MANAGED_UNAUTHORIZED")


@router.get("/ocr-managed/v1/models", include_in_schema=False)
async def probe(request: Request):
    _check_gateway(request)
    return {"object": "list", "data": [{"id": model, "object": "model"} for model in _candidate]}


@router.post("/ocr-managed/v1/chat/completions", include_in_schema=False)
async def invoke(request: Request):
    _check_gateway(request)
    payload = await request.json()
    key = str(payload.get("model") or "").removeprefix("manual/")
    target = _registered.get(key)
    if target is None:
        raise HTTPException(404, "OCR_MANAGED_MODEL_NOT_READY")
    node_id, model_id = target
    _, native, prompt = MODELS[model_id]
    images = []
    for message in payload.get("messages", []):
        if message.get("role") == "user" and isinstance(message.get("content"), list):
            pictures = [part for part in message["content"] if part.get("type") == "image_url"]
            images.extend(pictures)
            if pictures:
                message["content"] = [{"type": "text", "text": prompt}, *pictures]
    if len(images) != 1:
        raise HTTPException(400, "OCR_MANAGED_IMAGE_REQUIRED")
    if node_id != PRIMARY:
        url = str(images[0].get("image_url", {}).get("url") or "")
        metadata, sep, data = url.partition(",")
        if not sep or metadata not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
            raise HTTPException(400, "OCR_MANAGED_IMAGE_REQUIRED")
        result = await scheduler_admin.request("POST", node_path(node_id, "ocr"), {
            "model": native, "image": data, "prompt": prompt,
        }, timeout=185)
        return {"object": "chat.completion", "model": key, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": result["text"]}, "finish_reason": "stop"},
        ]}
    payload["stream"] = False
    payload["options"] = {"num_ctx": OCR_CONTEXT}
    payload["model"] = native
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            response = await client.post(
                f"{settings.ocr_ollama_api_url.rstrip('/')}/v1/chat/completions", json=payload,
            )
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "OCR_MANAGED_RUNTIME_FAILED") from None
