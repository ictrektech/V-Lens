"""Admin-only OCR worker node management.

The page lists scheduler targets, deploys the dedicated OCR worker image,
then registers the worker's OpenAI-compatible
endpoint as a V-Scheduler OCR upstream. OCR requests keep flowing through
``/v1/ocr``; this module only manages the nodes behind it.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app import config as app_config
from app.auth import current_user, require_admin
from app.config import get_settings
from app.services import ocr_service, scheduler_admin, worker_weights

router = APIRouter(prefix="/api/nodes", tags=["Nodes"])
weights_router = APIRouter(prefix="/api/nodes", tags=["Node weights"])

_UPSTREAM_PREFIX = "v-lens-ocr"
_HEALTH_TIMEOUT_SECONDS = 5.0
_MODEL_SLUG_RE = re.compile(r"[^\w.-]+")
_registration_lock = asyncio.Lock()
logger = logging.getLogger(__name__)


async def reconcile_worker_catalog() -> None:
    """Push weights to new workers and register them when ready.

    Image Studio's flow is deploy -> prepare -> register without an operator
    clicking through it. The push takes minutes, so it runs as a background
    task per deployment while the loop keeps registering other nodes.
    """
    registered: dict[str, str] = {}
    pushing: dict[str, asyncio.Task] = {}
    while True:
        overview = await _build_overview()
        running = [
            row for row in overview.deployments if row.state == "running" and row.endpoint
        ]
        running_ids = {row.id for row in running}
        registered = {key: value for key, value in registered.items() if key in running_ids}
        for key, task in list(pushing.items()):
            if task.done():
                pushing.pop(key)
                if not task.cancelled() and task.exception() is not None:
                    logger.warning("Auto weight push for %s ended: %s", key, task.exception())
        for row in running:
            if not row.upstream_ready and row.id not in pushing:
                pushing[row.id] = asyncio.create_task(
                    _auto_push_weights(row.id, row.endpoint)
                )
            if row.upstream_ready and registered.get(row.id) == row.endpoint:
                continue
            try:
                await _register_running_worker(row.id)
            except HTTPException as exc:
                if exc.detail not in ("NODE_MODEL_NOT_READY", "NODE_WORKER_NOT_RUNNING"):
                    logger.warning("Could not register OCR worker %s (HTTP %s)", row.id, exc.status_code)
            else:
                registered[row.id] = row.endpoint
        await asyncio.sleep(15)


async def _auto_push_weights(deployment_id: str, endpoint: str) -> None:
    try:
        await _ensure_weights(get_settings(), deployment_id, endpoint)
    except HTTPException as exc:
        logger.warning("Auto weight push for %s failed (%s)", deployment_id, exc.detail)
    except Exception:  # noqa: BLE001 - a broken node must not stop the loop
        logger.exception("Auto weight push for %s crashed", deployment_id)


def _worker_key(settings, *, create: bool = False) -> str:
    configured = settings.v_lens_worker_endpoint_key.strip()
    if configured:
        return configured
    path = Path(app_config.get_env_file_path()).with_name(".ocr-worker-key")
    try:
        try:
            return path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            if not create:
                return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent) as pending:
            pending.write(secrets.token_hex(32))
            pending.flush()
            try:
                os.link(pending.name, path)
            except FileExistsError:
                pass
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        raise HTTPException(status_code=503, detail="NODE_WORKER_KEY_UNAVAILABLE") from None


class NodeTarget(BaseModel):
    kind: Literal["ssh", "cluster"]
    node_id: str
    name: str
    profile: str
    image: str


class NodeDeployment(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    id: str
    state: str
    target_kind: str
    target_id: str
    node_name: str | None = None
    profile: str
    image: str
    endpoint: str | None = None
    upstream_id: str | None = None
    upstream_name: str | None = None
    upstream_ready: bool = False
    ocr_active: bool = False
    model_id: str | None = None
    # One status object for the model pipeline, so the row and the weight
    # dialog do not tell different stories.
    model_state: str = "none"  # none | waiting | pushing | importing | ready | failed
    model_progress: int = 0
    model_downloaded_bytes: int = 0
    model_total_bytes: int = 0
    model_message: str = ""
    ocr_state: str = "unregistered"  # unregistered | registered
    last_error: str | None = None


class NodeUpstream(BaseModel):
    id: str
    name: str
    protocol: str
    base_url: str
    models: list[dict] = Field(default_factory=list)


class NodeRow(BaseModel):
    """One inventory node merged with the deployment operators act on.

    The scheduler keeps every deployment record as history, so the same node
    accumulates rows across deploy/stop/remove cycles. ``deployment`` carries
    the record worth showing (running first, else the latest) and
    ``history_count`` how many records were folded into this row.
    """

    kind: str
    node_id: str
    name: str
    profile: str
    image: str
    deployable: bool = False
    deployment: NodeDeployment | None = None
    history_count: int = 0


class NodesOverview(BaseModel):
    configured: bool
    default_deployment_id: str = ""
    message: str = ""
    worker_image: str = ""
    targets: list[NodeTarget] = Field(default_factory=list)
    deployments: list[NodeDeployment] = Field(default_factory=list)
    nodes: list[NodeRow] = Field(default_factory=list)
    upstreams: list[NodeUpstream] = Field(default_factory=list)


class DeployRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["ssh", "cluster"]
    node_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,96}$")
    profile: str = Field(default="", pattern=r"^[A-Za-z0-9_.-]{0,96}$")
    request_key: str = Field(default="", pattern=r"^[A-Za-z0-9_.-]{0,96}$")


class DeployReceipt(BaseModel):
    id: str
    state: str


class OcrNodeOption(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    model_id: str
    deployment_id: str
    node_name: str
    profile: str


class OcrNodesResponse(BaseModel):
    current: str
    options: list[OcrNodeOption] = Field(default_factory=list)


class OcrSelectionRequest(BaseModel):
    deployment_id: str = Field(max_length=128)


@router.get("/me")
async def node_admin_me(user: str = Depends(require_admin)) -> dict:
    return {"username": user, "is_admin": True}


def _node_name(node: dict) -> str:
    for key in ("name", "hostname"):
        value = node.get(key)
        if isinstance(value, str) and value.strip() and value != node.get("id"):
            return value.strip()
    return str(node.get("id") or node.get("profile") or "")


def _node_names(inventory: dict) -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    for kind, field in (("ssh", "items"), ("cluster", "cluster_nodes")):
        for node in inventory.get(field, []) or []:
            if isinstance(node, dict) and node.get("id"):
                names[(kind, str(node["id"]))] = _node_name(node)
    return names


def _targets(inventory: dict, grant: dict | None) -> list[NodeTarget]:
    authorized: set[tuple[str, str, str]] | None = None
    if isinstance(grant, dict) and isinstance(grant.get("targets"), list):
        rows = [
            (str(row.get("kind")), str(row.get("id")), str(row.get("profile")))
            for row in grant["targets"]
            if isinstance(row, dict)
        ]
        # An empty grant means the app has not been authorized yet. Admins need
        # to see nodes to choose one; deploy grants access for the selected node.
        authorized = set(rows) if rows or grant.get("automatic") else None
    rows: list[NodeTarget] = []
    for kind, field in (("ssh", "items"), ("cluster", "cluster_nodes")):
        for node in inventory.get(field, []) or []:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            profile = str(node.get("profile") or "")
            image = scheduler_admin.image_for_profile(profile)
            if authorized is not None and (kind, str(node["id"]), profile) not in authorized:
                continue
            rows.append(
                NodeTarget(
                    kind=kind,  # type: ignore[arg-type]
                    node_id=str(node["id"]),
                    name=_node_name(node),
                    profile=profile,
                    image=image,
                )
            )
    return rows


def _upstreams(rows: list[dict]) -> list[NodeUpstream]:
    result: list[NodeUpstream] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        if not name.startswith(_UPSTREAM_PREFIX):
            continue
        models = row.get("models")
        result.append(
            NodeUpstream(
                id=str(row.get("id") or ""),
                name=name,
                protocol=str(row.get("protocol") or ""),
                base_url=str(row.get("base_url") or ""),
                models=models if isinstance(models, list) else [],
            )
        )
    return result


def _endpoint(value: object) -> str | None:
    raw = str(value or "").strip()
    return raw or None


def _worker_base(endpoint: str) -> str:
    if endpoint.startswith(("http://", "https://")):
        return endpoint.rstrip("/")
    return f"http://{endpoint}".rstrip("/")


def _node_slug(node_name: str, fallback: str) -> str:
    """Turn a node name into a catalog-safe suffix (``192`` → ``192``)."""
    slug = _MODEL_SLUG_RE.sub("-", (node_name or "").strip()).strip("-.")
    return slug or fallback


def _upstream_name(deployment_id: str, node_name: str) -> str:
    return f"{_UPSTREAM_PREFIX}-{_node_slug(node_name, deployment_id[:8])}"


def _worker_native(settings, deployment_id: str, node_name: str) -> str:
    """Per-node model id: the node name makes the catalog entry self-explanatory."""
    base = (settings.ocr_model_name or "paddleocr-vl").strip() or "paddleocr-vl"
    return f"{base}-{_node_slug(node_name, deployment_id[:8])}"


def _worker_model_id(settings, deployment_id: str, node_name: str) -> str:
    # V-Scheduler prefixes every manual upstream with "manual".
    return f"manual/{_worker_native(settings, deployment_id, node_name)}"


def _model_payload(protocol: str, native: str) -> list[dict]:
    if protocol == "openai":
        # /v1/ocr routing requires the declared "ocr" endpoint (2026-12-02
        # gateway behavior: the "ocr" capability alone is not enough).
        capabilities, endpoints = ["ocr", "vision"], ["chat_completions", "ocr"]
    else:
        capabilities, endpoints = ["ocr"], ["ocr"]
    return [{"id": native, "capabilities": capabilities, "endpoints": endpoints}]


async def _upsert_ocr_upstream(
    name: str, base_url: str, api_key: str, protocol: str, native: str
) -> dict:
    """Create or update the upstream owned by one worker deployment."""
    payload = {
        "name": name,
        "protocol": protocol,
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "models": _model_payload(protocol, native),
    }
    existing = next(
        (
            item
            for item in await scheduler_admin.list_upstreams()
            if isinstance(item, dict) and item.get("name") == name
        ),
        None,
    )
    if existing and existing.get("id"):
        return await scheduler_admin.update_upstream(str(existing["id"]), payload)
    return await scheduler_admin.create_upstream(payload)


def _persist_selection(model_id: str, deployment_id: str) -> None:
    """Persist the selected node so a restart keeps routing OCR to it."""
    from app.routers.settings import _update_env_file

    values = {
        "V_SCHEDULER_OCR_OVERRIDE_MODEL": model_id,
        "V_LENS_OCR_DEPLOYMENT_ID": deployment_id,
    }
    for key, value in values.items():
        os.environ[key] = value
    _update_env_file(values)
    app_config.clear_settings_cache()


async def _deployment_node_name(row: dict) -> str:
    """Resolve the node label used in the model id (falls back to the target id)."""
    target_kind = str(row.get("target_kind") or "")
    target_id = str(row.get("target_id") or "")
    try:
        names = _node_names(await scheduler_admin.list_nodes())
    except HTTPException:
        return target_id
    return names.get((target_kind, target_id)) or target_id


async def _register_worker(
    settings,
    deployment_id: str,
    endpoint: str,
    health: dict,
    node_name: str,
) -> dict:
    if health.get("model_ready") is False:
        raise HTTPException(status_code=409, detail="NODE_MODEL_NOT_READY")
    name = _upstream_name(deployment_id, node_name)
    native = _worker_native(settings, deployment_id, node_name)
    upstream = await _upsert_ocr_upstream(
        name,
        f"{_worker_base(endpoint)}/v1",
        _worker_key(settings),
        "openai",
        native,
    )
    upstream_id = str(upstream.get("id") or "")
    if not upstream_id:
        raise HTTPException(status_code=502, detail="SCHEDULER_INVALID_RESPONSE")
    await scheduler_admin.set_model_routing(f"{upstream_id}/{native}", direct=True)
    model_id = _worker_model_id(settings, deployment_id, node_name)
    return {
        "upstream_id": upstream_id,
        "upstream_name": name,
        "deployment_id": deployment_id,
        "model_id": model_id,
        "ready": True,
    }


async def _delete_node_upstream(deployment_id: str, node_name: str) -> None:
    name = _upstream_name(deployment_id, node_name)
    existing = next(
        (
            item
            for item in await scheduler_admin.list_upstreams()
            if isinstance(item, dict) and item.get("name") == name
        ),
        None,
    )
    if existing and existing.get("id"):
        try:
            await scheduler_admin.delete_upstream(str(existing["id"]))
        except HTTPException:
            pass


_STATE_RANK = (
    "running",
    "pending",
    "stopping",
    "failed",
    "cleanup_failed",
    "stopped",
    "deleting",
    "removed",
)


def _preferred_deployment(rows: list[NodeDeployment]) -> NodeDeployment | None:
    """The record operators should act on: running beats newer-but-dead ones.

    ``removed`` records are history only. They must not keep a node looking
    "deployed" (with a delete button that cannot bring the deploy button back)
    after an operator removes the instance.
    """
    rows = [row for row in rows if row.state != "removed"]
    if not rows:
        return None

    def rank(row: NodeDeployment) -> int:
        try:
            return _STATE_RANK.index(row.state)
        except ValueError:
            return len(_STATE_RANK)

    best: NodeDeployment | None = None
    best_rank = len(_STATE_RANK) + 1
    for row in reversed(rows):
        if rank(row) < best_rank:
            best, best_rank = row, rank(row)
    return best


def _node_rows(
    inventory: dict,
    deployments: list[NodeDeployment],
    targets: list[NodeTarget],
) -> list[NodeRow]:
    """Fold deployment history into one row per node, ready for the UI."""
    grouped: dict[tuple[str, str], list[NodeDeployment]] = {}
    for row in deployments:
        grouped.setdefault((row.target_kind, row.target_id), []).append(row)

    target_by_key = {(row.kind, row.node_id): row for row in targets}
    rows: list[NodeRow] = []
    for kind, field in (("ssh", "items"), ("cluster", "cluster_nodes")):
        for node in inventory.get(field, []) or []:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            node_id = str(node["id"])
            history = grouped.pop((kind, node_id), [])
            profile = str(node.get("profile") or "")
            target = target_by_key.get((kind, node_id))
            rows.append(
                NodeRow(
                    kind=kind,
                    node_id=node_id,
                    name=_node_name(node),
                    profile=profile,
                    image=target.image if target else scheduler_admin.image_for_profile(profile),
                    deployable=target is not None,
                    deployment=_preferred_deployment(history),
                    history_count=len(history),
                )
            )
    # Deployments whose target left the inventory stay visible as orphans so
    # a stopped node never silently disappears from the page.
    for (kind, node_id), history in grouped.items():
        current = _preferred_deployment(history)
        rows.append(
            NodeRow(
                kind=kind,
                node_id=node_id,
                name=((current.node_name if current else None) or node_id),
                profile=current.profile if current else "",
                image=current.image if current else "",
                deployable=False,
                deployment=current,
                history_count=len(history),
            )
        )
    return rows


async def _build_overview() -> NodesOverview:
    settings = get_settings()
    worker_image = (settings.v_lens_worker_image or "").strip()
    has_image = bool(worker_image or settings.v_lens_worker_images.strip() or settings.v_lens_packaged_worker_images.strip() not in ("", "{}"))
    overview = NodesOverview(
        configured=has_image and bool(settings.v_scheduler_base_url.strip()),
        default_deployment_id=settings.v_lens_ocr_deployment_id.strip(),
        worker_image=worker_image or ("按 profile 配置" if has_image else ""),
    )
    if not overview.configured:
        overview.message = "NODE_WORKER_IMAGE_NOT_CONFIGURED"

    try:
        inventory = await scheduler_admin.list_nodes()
    except HTTPException as exc:
        overview.message = str(exc.detail)
        return overview

    try:
        grant = await scheduler_admin.deployment_access(settings.v_lens_worker_app_id)
    except HTTPException:
        grant = None

    try:
        deployment_rows = (await scheduler_admin.list_deployments()).get("items") or []
    except HTTPException:
        deployment_rows = []

    try:
        upstream_rows = await scheduler_admin.list_upstreams()
    except HTTPException:
        upstream_rows = []

    upstreams = _upstreams(upstream_rows)
    by_name = {row.name: row for row in upstreams}
    effective = ocr_service.effective_ocr_model(settings)
    names = _node_names(inventory)

    deployments: list[NodeDeployment] = []
    for row in deployment_rows:
        if not isinstance(row, dict):
            continue
        config = row.get("config") if isinstance(row.get("config"), dict) else {}
        if row.get("app_id") != settings.v_lens_worker_app_id:
            continue
        if config.get("mode") not in (settings.v_lens_worker_mode, "application-backend-v1"):
            continue
        deployment_id = str(row.get("id") or "")
        target_kind = str(row.get("target_kind") or "")
        target_id = str(row.get("target_id") or "")
        node_name = names.get((target_kind, target_id)) or target_id
        upstream = by_name.get(_upstream_name(deployment_id, node_name))
        model_id = _worker_model_id(settings, deployment_id, node_name)
        upstream_ready = bool(upstream and upstream.protocol == "openai")
        push = worker_weights.push_snapshot(deployment_id)
        done = int(push.get("downloaded_bytes") or 0)
        total = int(push.get("total_bytes") or 0)
        state = str(row.get("state") or "")
        if upstream_ready:
            model_state, progress = "ready", 100
        elif state == "running" and push.get("state") == "pushing":
            model_state = "pushing"
            progress = min(100, round(100 * done / total)) if total else 0
        elif state == "running" and push.get("state") == "importing":
            model_state, progress = "importing", 100
        elif state == "running" and push.get("state") == "failed":
            model_state = "failed"
            progress = min(100, round(100 * done / total)) if total else 0
        elif state == "running":
            model_state, progress = "waiting", 0
        else:
            model_state, progress = "none", 0
        deployments.append(
            NodeDeployment(
                id=deployment_id,
                state=str(row.get("state") or ""),
                target_kind=target_kind,
                target_id=target_id,
                node_name=node_name,
                profile=str(row.get("profile") or config.get("profile") or ""),
                image=str(row.get("image") or ""),
                endpoint=_endpoint(row.get("endpoint")),
                upstream_id=upstream.id if upstream else None,
                upstream_name=upstream.name if upstream else None,
                upstream_ready=upstream_ready,
                ocr_active=bool(upstream and model_id == effective),
                model_id=model_id if upstream else None,
                model_state=model_state,
                model_progress=progress,
                model_downloaded_bytes=done,
                model_total_bytes=total,
                model_message=str(push.get("message") or ""),
                ocr_state="registered" if upstream_ready else "unregistered",
                last_error=str(row.get("last_error") or "") or None,
            )
        )

    overview.targets = _targets(inventory, grant)
    overview.deployments = deployments
    overview.nodes = _node_rows(inventory, deployments, overview.targets)
    overview.upstreams = upstreams
    return overview


@router.get("/overview", response_model=NodesOverview)
async def nodes_overview(_: str = Depends(require_admin)) -> NodesOverview:
    return await _build_overview()


@router.get("/available")
async def available_ocr_nodes(user: str = Depends(current_user)) -> dict:
    """Registered, running OCR workers for per-invoice selection."""
    overview = await _build_overview()
    rows = []
    for row in overview.deployments:
        if row.state == "running" and row.endpoint and row.upstream_ready and row.model_id:
            rows.append(
                {
                    "model_id": row.model_id,
                    "node_name": row.node_name or row.target_id,
                    "profile": row.profile,
                }
            )
    return {"nodes": rows}


async def ensure_running_ocr_node(model_id: str) -> dict:
    """Validate a user-selected OCR node; 409 when it is not running."""
    overview = await _build_overview()
    for row in overview.deployments:
        if row.state == "running" and row.endpoint and row.upstream_ready and row.model_id == model_id:
            return {"model_id": model_id, "node_name": row.node_name or row.target_id}
    raise HTTPException(status_code=409, detail="OCR_NODE_NOT_AVAILABLE")


@router.post("/deployments", response_model=DeployReceipt)
async def deploy_worker(
    payload: DeployRequest, _: str = Depends(require_admin)
) -> DeployReceipt:
    settings = get_settings()
    profile = payload.profile
    if not profile:
        inventory = await scheduler_admin.list_nodes()
        for kind, field in (("ssh", "items"), ("cluster", "cluster_nodes")):
            if kind != payload.kind:
                continue
            for node in inventory.get(field, []) or []:
                if isinstance(node, dict) and str(node.get("id")) == payload.node_id:
                    profile = str(node.get("profile") or "")
                    break
    if not profile:
        raise HTTPException(status_code=400, detail="NODE_PROFILE_REQUIRED")

    image = scheduler_admin.image_for_profile(profile)
    if not image:
        raise HTTPException(status_code=400, detail="NODE_WORKER_IMAGE_NOT_CONFIGURED")
    dedicated = scheduler_admin.image_repository(image).endswith("/v-lens-ocr-worker")
    endpoint_key = _worker_key(settings, create=dedicated)
    if dedicated and not endpoint_key:
        raise HTTPException(status_code=409, detail="NODE_WORKER_KEY_REQUIRED")

    target = {"kind": payload.kind, "id": payload.node_id, "profile": profile}
    access = await scheduler_admin.deployment_access(settings.v_lens_worker_app_id)
    packaged = access.get("images") or {}
    automatic = packaged.get(profile) == image
    if not automatic:
        await scheduler_admin.ensure_deployment_access(settings.v_lens_worker_app_id, target, image)
    request_key = payload.request_key or f"v-lens-{payload.node_id}-{uuid4().hex[:12]}"
    config = {
        "mode": "application-backend-v1" if automatic else settings.v_lens_worker_mode,
        "profile": profile,
        "endpoint_key": endpoint_key,
        "model_transport": "push",
        "ocr_model_name": settings.ocr_model_name,
        "ocr_model_repo": settings.ocr_model_repo,
    }
    if settings.v_lens_worker_model_hub_url:
        config["model_hub_url"] = settings.v_lens_worker_model_hub_url
    if settings.v_lens_worker_model_root:
        # The worker reads the shared model export at /modelhub; model_root is
        # the container path, while the mount source is the node's host path.
        config["model_root"] = "/modelhub"
        config["mounts"] = [
            {
                "source": settings.v_lens_worker_model_root,
                "target": "/modelhub",
                "read_only": True,
            }
        ]
    if settings.v_lens_worker_model_source_url:
        config["model_source_url"] = settings.v_lens_worker_model_source_url
        config["model_source_key"] = endpoint_key
    record = await scheduler_admin.create_deployment(
        {
            "app_id": settings.v_lens_worker_app_id,
            "request_key": request_key,
            "target": target,
            "image": image,
            "container_port": 18080,
            "config": config,
        }
    )
    return DeployReceipt(
        id=str(record.get("id") or ""), state=str(record.get("state") or "")
    )


async def _deployment(deployment_id: str) -> dict:
    row = await scheduler_admin.get_deployment(deployment_id)
    settings = get_settings()
    config = row.get("config")
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            config = {}
    if not isinstance(config, dict):
        config = {}
    if row.get("app_id") != settings.v_lens_worker_app_id:
        raise HTTPException(status_code=404, detail="NODE_DEPLOYMENT_NOT_FOUND")
    if config.get("mode") not in (None, settings.v_lens_worker_mode, "application-backend-v1"):
        raise HTTPException(status_code=404, detail="NODE_DEPLOYMENT_NOT_FOUND")
    return row


async def _check_health(endpoint: str) -> dict:
    url = f"{_worker_base(endpoint)}/health"
    try:
        async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_SECONDS) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="NODE_WORKER_UNREACHABLE") from exc
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="NODE_WORKER_UNHEALTHY")
    try:
        body = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="NODE_WORKER_INVALID_RESPONSE") from exc
    if not isinstance(body, dict) or body.get("status") not in ("ok", "ready"):
        raise HTTPException(status_code=502, detail="NODE_WORKER_UNHEALTHY")
    return body


_MODEL_LOCKS: dict[str, asyncio.Lock] = {}


def _model_lock(deployment_id: str) -> asyncio.Lock:
    lock = _MODEL_LOCKS.get(deployment_id)
    if lock is None:
        lock = asyncio.Lock()
        _MODEL_LOCKS[deployment_id] = lock
    return lock


async def _wait_model_ready(endpoint: str, seconds: int) -> dict:
    """Poll the worker until ollama has the model (import takes a while)."""
    deadline = time.monotonic() + max(seconds, 1)
    while time.monotonic() < deadline:
        health = await _check_health(endpoint)
        if health.get("model_ready") is not False:
            return health
        await asyncio.sleep(5)
    raise HTTPException(status_code=409, detail="NODE_MODEL_NOT_READY")


async def _ensure_weights(settings, deployment_id: str, endpoint: str) -> dict | None:
    """Push the OCR bundle unless this worker shares it or already has it.

    A worker with a read-only shared mount imports the export itself, so the
    copy would be wasted. The per-deployment lock keeps two admin tabs (or a
    retried register) from writing the same transfer concurrently.
    """
    health = await _check_health(endpoint)
    if health.get("model_ready") is not False or health.get("shared_model"):
        return None
    async with _model_lock(deployment_id):
        health = await _check_health(endpoint)
        if health.get("model_ready") is not False or health.get("shared_model"):
            return None
        return await worker_weights.push_weights(deployment_id, settings)


@router.get("/deployments/{deployment_id}/health")
async def worker_health(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    row = await _deployment(deployment_id)
    endpoint = _endpoint(row.get("endpoint"))
    if not endpoint:
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    return await _check_health(endpoint)


@router.post("/deployments/{deployment_id}/register")
async def register_worker(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    """Prepare and register a worker on explicit request for API compatibility."""
    settings = get_settings()
    row = await _deployment(deployment_id)
    endpoint = _endpoint(row.get("endpoint"))
    if row.get("state") != "running" or not endpoint:
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    if (await _check_health(endpoint)).get("model_ready") is False:
        await _ensure_weights(settings, deployment_id, endpoint)
        await _wait_model_ready(endpoint, settings.v_lens_worker_model_wait_seconds)
    return await _register_running_worker(deployment_id)


async def _register_running_worker(deployment_id: str) -> dict:
    async with _registration_lock:
        return await _register_owned_worker(deployment_id)


async def _register_owned_worker(deployment_id: str) -> dict:
    settings = get_settings()
    row = await _deployment(deployment_id)
    if row.get("state") != "running":
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    endpoint = _endpoint(row.get("endpoint"))
    if not endpoint:
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    health = await _check_health(endpoint)
    return await _register_worker(
        settings,
        deployment_id,
        endpoint,
        health,
        await _deployment_node_name(row),
    )


@router.post("/deployments/{deployment_id}/weights")
async def prepare_worker_weights(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    """Push the OCR bundle to a running worker without switching OCR.

    Same transport as the registration path; kept separate so an operator can
    pre-stage a slow 1.9 GB transfer and check progress via ``/health``.
    """
    settings = get_settings()
    row = await _deployment(deployment_id)
    if row.get("state") != "running":
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    endpoint = _endpoint(row.get("endpoint"))
    if not endpoint:
        raise HTTPException(status_code=409, detail="NODE_WORKER_NOT_RUNNING")
    health = await _check_health(endpoint)
    if health.get("model_ready") is not False:
        return {"pushed": False, "model_ready": True, "reason": "ready"}
    if health.get("shared_model"):
        return {"pushed": False, "model_ready": False, "reason": "shared"}
    receipt = await _ensure_weights(settings, deployment_id, endpoint)
    if receipt is None:
        health = await _check_health(endpoint)
        ready = health.get("model_ready") is not False
        return {"pushed": False, "model_ready": ready, "reason": "ready" if ready else "shared"}
    return {"pushed": True, "model_ready": False, **receipt}


@router.get("/ocr-options", response_model=OcrNodesResponse)
async def ocr_node_options(_: str = Depends(require_admin)) -> OcrNodesResponse:
    """Every running worker exposes its own catalog model."""
    settings = get_settings()
    overview = await _build_overview()
    options = [
        OcrNodeOption(
            model_id=_worker_model_id(
                settings, row.id, row.node_name or row.target_id
            ),
            deployment_id=row.id,
            node_name=row.node_name or row.target_id,
            profile=row.profile,
        )
        for row in overview.deployments
        if row.state == "running" and row.endpoint
    ]
    return OcrNodesResponse(
        current=(settings.v_lens_ocr_deployment_id or "").strip(), options=options
    )


@router.put("/ocr-selection")
async def select_ocr_node(
    payload: OcrSelectionRequest, _: str = Depends(require_admin)
) -> dict:
    """Select a ready worker, or clear the override to use the primary node."""
    if not payload.deployment_id:
        _persist_selection("", "")
        return {
            "deployment_id": "",
            "model_id": ocr_service.effective_ocr_model(get_settings()),
        }
    async with _registration_lock:
        registration = await _register_owned_worker(payload.deployment_id)
        _persist_selection(registration["model_id"], payload.deployment_id)
    return registration


@router.post("/deployments/{deployment_id}/stop")
async def stop_worker(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    settings = get_settings()
    async with _registration_lock:
        node_name = await _deployment_node_name(await _deployment(deployment_id))
        record = await scheduler_admin.change_deployment(deployment_id, "stop")
        await _delete_node_upstream(deployment_id, node_name)
        if (settings.v_lens_ocr_deployment_id or "").strip() == deployment_id:
            _persist_selection("", "")
    return {"id": str(record.get("id") or deployment_id), "state": str(record.get("state") or "")}


@router.post("/deployments/{deployment_id}/start")
async def start_worker(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    await _deployment(deployment_id)
    record = await scheduler_admin.change_deployment(deployment_id, "start")
    return {"id": str(record.get("id") or deployment_id), "state": str(record.get("state") or "")}


@weights_router.get("/model-files/{owner}/{name}/{file_path:path}")
async def download_model_file(
    owner: str,
    name: str,
    file_path: str,
    x_v_lens_worker_key: str | None = Header(None, alias="X-V-Lens-Worker-Key"),
) -> FileResponse:
    """Stream one shared-model file to a branch worker that has no NFS mount."""
    settings = get_settings()
    expected = _worker_key(settings)
    if not expected or not hmac.compare_digest(x_v_lens_worker_key or "", expected):
        raise HTTPException(status_code=403, detail="INVALID_WORKER_KEY")
    if any(part in (".", "..") or not re.fullmatch(r"[\w.-]+", part) for part in (owner, name)):
        raise HTTPException(status_code=404, detail="MODEL_FILE_NOT_FOUND")
    root = Path(settings.ocr_model_shared_root or "/modelhub") / "export" / "ms" / owner / name / "current"
    base = root.resolve()
    target = (root / file_path).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=404, detail="MODEL_FILE_NOT_FOUND")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="MODEL_FILE_NOT_FOUND")
    return FileResponse(
        target, media_type="application/octet-stream", filename=target.name
    )


@router.delete("/deployments/{deployment_id}")
async def remove_worker(
    deployment_id: str, _: str = Depends(require_admin)
) -> dict:
    settings = get_settings()
    # Best effort: a stale upstream or an already-removed record must not make
    # the admin's delete fail. The scheduler delete is idempotent.
    try:
        node_name = await _deployment_node_name(await _deployment(deployment_id))
    except HTTPException:
        node_name = deployment_id[:8]
    try:
        await scheduler_admin.delete_deployment(deployment_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    try:
        await _delete_node_upstream(deployment_id, node_name)
    except HTTPException:
        pass
    if (settings.v_lens_ocr_deployment_id or "").strip() == deployment_id:
        _persist_selection("", "")
    return {"ok": True}
