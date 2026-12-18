"""Prepare OCR weights and expose models served by Scheduler-managed Ollama."""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request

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
_policies: dict[str, str] = {}
logger = logging.getLogger(__name__)


def weight_method(node: dict, runtime: dict) -> str:
    if node.get("app_model_hub_local") is True:
        return "download"
    if node.get("app_model_hub_nfs") is True:
        return "nfs"
    return "download" if runtime.get("placement") == "existing" else "ssh"


def node_path(node_id: str, suffix: str) -> str:
    return f"ollama-nodes/{quote(node_id, safe='')}/{suffix}"


def alias(model_id: str, node: str) -> str:
    return f"{model_id}--{node}"


def node_suffixes(records: list[tuple]) -> dict[str, str]:
    """Readable per-node alias suffix: the node display name, deduped.

    Platform model lists show these suffixes to users, so ``thor35`` must win
    over an opaque Scheduler node id. Two nodes sharing a name get ``-2``-style
    suffixes; ids remain the fallback when no name exists.
    """
    out: dict[str, str] = {}
    used: dict[str, str] = {}
    for node, target, _ in records:
        raw = str(target.get("name") or node)
        base = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw).strip("-").lower()[:48]
        base = base or node[:48].lower()
        suffix = base
        n = 2
        while suffix in used and used[suffix] != node:
            suffix = f"{base}-{n}"
            n += 1
        used[suffix] = node
        out[node] = suffix
    return out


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
    result = {PRIMARY: {"name": "primary", "profile": "", "method": "download", "runtime_state": "ready"}}
    runtimes = {row["node_id"]: row for row in runtime.get("items", [])}
    for node_id, node in nodes.items():
        if (not NODE_ID.fullmatch(node_id) or node_id == PRIMARY or not node.get("profile")
                or node.get("access_mode") == "local"):
            continue
        row = runtimes.get(node_id, {})
        result[node_id] = {
            "name": node.get("name") or node.get("hostname") or node_id,
            "profile": node["profile"],
            "method": weight_method(node, row),
            "runtime_state": ("pending" if row.get("weight_reconfiguring")
                              else row.get("state", "missing")),
            "last_error": row.get("last_error") or None,
            "updated_at": row.get("updated_at") or None,
            "local": node.get("app_model_hub_local") is True,
            "nfs_available": row.get("nfs_available") is True,
        }
    return result


async def catalog(node_id: str) -> dict[str, dict]:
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
        row["model_id"]: row for row in rows
        if isinstance(row, dict) and row.get("model_id") and row.get("shared_read_only") is not True
    }


async def installed(node_id: str) -> set[str]:
    return set(await catalog(node_id))


def matches_weights(row: dict, method: str, primary: dict) -> bool:
    if not row:
        return False
    transport = row.get("weight_transport")
    if method == "nfs":
        return bool(primary) and transport == "nfs" and row.get("shared_revision") == primary.get("version")
    if method == "ssh":
        return transport == "ssh"
    return transport not in {"nfs", "ssh"}


async def status():
    rows = await targets()
    active = {node: row for node, row in rows.items() if row["runtime_state"] == "ready"}
    exports = await asyncio.gather(*(catalog(node) for node in active), return_exceptions=True)
    catalogs = dict(zip(active, exports))
    primary = catalogs[PRIMARY]
    records = []
    for node, target in rows.items():
        current = catalogs.get(node)
        if not isinstance(current, dict):
            records.append((node, target, current))
            continue
        method = target["method"]
        if method == "nfs" and not isinstance(primary, dict):
            records.append((node, target, primary))
            continue
        ready = set(current) if node == PRIMARY else {
            model for model, row in current.items()
            if matches_weights(row, method, primary.get(model, {}) if isinstance(primary, dict) else {})
            # A locally copied model works regardless of the node's preferred
            # transfer method: the method only picks how to prepare it.
            or row.get("weight_transport") in {None, "ssh", "download"}
        }
        records.append((node, target, ready))
    return records


async def prepare_nfs(node: str, ready: set[str], primary: dict) -> None:
    jobs = await scheduler_admin.request("GET", node_path(node, "transfers"))
    if any(job["state"] in {"queued", "running"} for job in jobs.get("items", [])):
        return
    for _card, (_, model, _) in MODELS.items():
        native = f"ollama://{model}"
        if native not in primary or native in ready:
            continue
        await scheduler_admin.request("POST", node_path(node, "transfers"), {
            "source": "ollama", "model_id": model, "method": "nfs",
        })
        break


async def progress(node_id: str) -> dict[str, dict]:
    if node_id == PRIMARY:
        rows = await primary_hub("GET", "tasks")
        states = {"PENDING": "preparing", "DOWNLOADING": "preparing", "VERIFYING": "preparing", "FAILED": "failed"}
    else:
        response = await scheduler_admin.request("GET", node_path(node_id, "transfers"))
        rows = response.get("items", [])
        states = {"queued": "preparing", "running": "preparing", "failed": "failed"}
    result: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        phase = row.get("phase", row.get("state"))
        state = states.get(phase)
        if not state:
            continue
        model = row.get("model_id")
        if not isinstance(model, str) or model in result:
            continue
        received = row.get("bytes_received", row.get("downloaded_bytes"))
        total = row.get("bytes_total", row.get("total_bytes"))
        received = int(received) if isinstance(received, (int, float)) and received >= 0 else 0
        total = int(total) if isinstance(total, (int, float)) and total > 0 else 0
        fraction = row.get("progress")
        if not isinstance(fraction, (int, float)) or not 0 <= fraction <= 1:
            fraction = (received / total) if total else None
        result[model] = {
            "state": state,
            "bytes_received": received,
            "bytes_total": total,
            "progress": fraction,
        }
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
        try:
            tasks = await primary_hub("GET", "tasks")
        except HTTPException:
            tasks = []
        rows = tasks if isinstance(tasks, list) else tasks.get("items", []) if isinstance(tasks, dict) else []
        failed = any(
            isinstance(row, dict)
            and row.get("model_id") == f"ollama://{model}"
            and str(row.get("phase") or row.get("state") or "").upper() == "FAILED"
            for row in rows
        )
        if failed:
            raise HTTPException(409, "PRIMARY_WEIGHTS_NOT_READY")
        await asyncio.sleep(15)
    await scheduler_admin.request("POST", node_path(node_id, "transfers"), {
        "source": "ollama", "model_id": model, "method": method,
    })


async def targets_snapshot() -> list[dict]:
    """Targets with per-model states and Scheduler transfer progress."""
    records = await status()
    suffixes = node_suffixes(records)
    active = [node for node, target, _ in records if target["runtime_state"] == "ready"]
    jobs = await asyncio.gather(*(progress(node) for node in active), return_exceptions=True)
    progress_by_node = dict(zip(active, jobs))
    primary_info: dict[str, dict] = {}
    if _pending:
        try:
            primary_info = await progress(PRIMARY)
        except (HTTPException, httpx.HTTPError):
            primary_info = {}
    rows = []
    for node, target, exported in records:
        current = progress_by_node.get(node)
        current = current if isinstance(current, dict) else {}
        models: dict[str, str] = {}
        model_progress: dict[str, dict] = {}
        if isinstance(exported, set):
            for model_id, (_, model, _) in MODELS.items():
                native = f"ollama://{model}"
                info = current.get(native)
                if native in exported:
                    state = "ready"
                elif (node, model_id) in _errors:
                    state = "failed"
                elif (node, model_id) in _pending:
                    state = "preparing"
                    # The main node may still be pulling the source weights
                    # before the branch transfer exists; surface that progress.
                    if info is None and node != PRIMARY:
                        info = primary_info.get(native)
                elif info:
                    state = info["state"]
                else:
                    state = "missing"
                models[model_id] = state
                entry = {"state": state, "bytes_received": 0, "bytes_total": 0, "progress": None}
                if info and state != "ready":
                    entry.update(info)
                    entry["state"] = state
                model_progress[model_id] = entry
        rows.append({
            "id": node, **target,
            "model_ids": {model_id: f"manual/{alias(model_id, suffixes[node])}" for model_id in MODELS},
            "models": models,
            "model_progress": model_progress,
        })
    return rows


@router.get("/api/ocr/managed/targets")
async def managed_targets(_: str = Depends(require_admin)):
    return {"targets": await targets_snapshot()}


@router.post("/api/ocr/managed/{node_id}/{model_id}/prepare", status_code=202)
async def prepare(
    node_id: str,
    model_id: str,
    _: str = Depends(require_admin),
    method: str | None = None,
):
    target = (await targets()).get(node_id)
    if target is None or model_id not in MODELS:
        raise HTTPException(404, "OCR_MANAGED_TARGET_NOT_FOUND")
    if target["runtime_state"] != "ready":
        raise HTTPException(409, "OCR_MANAGED_RUNTIME_NOT_READY")
    if method is not None and method not in {"nfs", "download"}:
        raise HTTPException(400, "OCR_MANAGED_INVALID_METHOD")
    model = MODELS[model_id][1]
    native = f"ollama://{model}"
    current = await catalog(node_id)
    method = method or target["method"]
    primary = await catalog(PRIMARY) if method == "nfs" else {}
    if ((node_id == PRIMARY and native in current)
        or (node_id != PRIMARY and matches_weights(current.get(native, {}), method, primary.get(native, {})))):
        return {"state": "ready"}
    if method == "nfs":
        if native not in primary or not target.get("nfs_available"):
            raise HTTPException(409, "PRIMARY_WEIGHTS_NOT_READY")
        await prepare_nfs(node_id, set(), {native: primary[native]})
        return {"state": "preparing"}
    key = (node_id, model_id)
    if node_id == PRIMARY:
        await request_primary(model)
    elif method == "download":
        if model_id == "paddleocr-vl-1.6":
            # Locally imported ModelScope weights have no Ollama registry name;
            # a target-node pull can only hang/fail. Use NFS shared weights.
            raise HTTPException(409, "OCR_MANAGED_DOWNLOAD_SOURCE_UNAVAILABLE")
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


PLATFORM_FIX_STATES = {"failed", "remove_failed"}


def scheduler_error_payload(error: HTTPException) -> dict:
    """Turn a scheduler rejection into a diagnosable payload for the frontend.

    Keeps the original error code; carries the scheduler's request_id / raw
    message when it provided them. V-Lens never rewrites scheduler records, so
    recovery guidance points to the platform instead of an in-app fix.
    """
    code = error.detail if isinstance(error.detail, str) else ""
    payload = {"code": code or "SCHEDULER_REJECTED"}
    extras = getattr(error, "extras", None)
    if isinstance(extras, dict):
        if extras.get("request_id"):
            payload["request_id"] = extras["request_id"]
        if extras.get("msg") and not payload.get("request_id"):
            payload["scheduler_message"] = str(extras["msg"])
    return payload


@router.put("/api/ocr/managed/{node_id}/runtime")
async def ensure_runtime(node_id: str, mode: str = Query(pattern=r"^(managed|existing)$"),
                         _: str = Depends(require_admin)):
    target = (await targets()).get(node_id)
    if node_id == PRIMARY or target is None:
        raise HTTPException(404, "OCR_MANAGED_TARGET_NOT_FOUND")
    state = target.get("runtime_state")
    if state in PLATFORM_FIX_STATES:
        # Pre-check: a failed/remove_failed record means the scheduler state
        # machine is stuck; retrying deploy would just return BUSY forever.
        raise HTTPException(409, {
            "code": "OCR_NODE_RUNTIME_NEEDS_PLATFORM_FIX",
            "node_id": node_id,
            "state": state,
            "last_error": target.get("last_error"),
        })
    try:
        return await scheduler_admin.request(
            "PUT", f"ollama-nodes/{quote(node_id, safe='')}?mode={mode}")
    except HTTPException as error:
        raise HTTPException(error.status_code, scheduler_error_payload(error)) from None


async def synchronize() -> None:
    records = await status()
    suffixes = node_suffixes(records)
    ready = {}
    for node, target, exported in records:
        method = target["method"]
        if isinstance(exported, set):
            for model_id, (_, model, _) in MODELS.items():
                if f"ollama://{model}" in exported:
                    ready[alias(model_id, suffixes[node])] = (node, model_id)
        elif isinstance(exported, Exception) and _policies.get(node) == method:
            ready.update((key, value) for key, value in _registered.items() if value[0] == node)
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
    _policies.clear()
    _policies.update((node, target["method"]) for node, target, _ in records)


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
        }, timeout=600)
        return {"object": "chat.completion", "model": key, "choices": [
            {"index": 0, "message": {"role": "assistant", "content": result["text"]}, "finish_reason": "stop"},
        ]}
    payload["stream"] = False
    payload["options"] = {"num_ctx": OCR_CONTEXT}
    payload["model"] = native
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=600) as client:
            response = await client.post(
                f"{settings.ocr_ollama_api_url.rstrip('/')}/v1/chat/completions", json=payload,
            )
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "OCR_MANAGED_RUNTIME_FAILED") from None
