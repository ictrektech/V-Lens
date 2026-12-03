"""Worker-mode entrypoint for an OCR node.

The same image runs in two modes:

* ``V_LENS_MODE=normal`` starts :mod:`app.main` (UI, database, business API);
* ``V_LENS_MODE=worker`` starts this module. It exposes only the OCR worker
  surface: ``/health`` for readiness and ``/v1/*`` as an authenticated proxy to
  the local ollama runtime. No database, no UI, no user tenancy.

The target node does not need V-Scheduler installed. The main node deploys this
container, registers ``/v1`` as an OpenAI-protocol OCR upstream, and keeps
calling the scheduler's ``/v1/ocr`` endpoint.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from app.config import get_settings
from app.services.ocr_model_provision import (
    import_transferred,
    model_name,
    ollama_api_url,
    schedule_model_provisioning,
    snapshot,
)
from app.services.weight_transfers import (
    WeightTransfers,
    require_worker_channel,
    transfer_routes,
)

logger = logging.getLogger(__name__)

WORKER_MODE = "v-lens-worker-v1"
DEFAULT_WORKER_MODEL_REPO = "megemini/PaddleOCR-VL-GGUF"
DEFAULT_SHARED_MODELS = Path("/modelhub-shared")
_PROXY_TIMEOUT_SECONDS = 300.0

app = FastAPI(title="V-Lens OCR Worker", version="1.0.0")


def _shared_models() -> Path | None:
    """Read-only shared model mount, when the target node has one."""
    try:
        return DEFAULT_SHARED_MODELS if DEFAULT_SHARED_MODELS.is_dir() else None
    except OSError:
        return None


def _shared_model_ready(settings) -> bool:
    """True only when this node's shared mount actually holds the OCR export.

    A mount that lacks the repository would otherwise make the main node skip
    the push and leave the worker waiting forever.
    """
    repository = (settings.ocr_model_repo or "").strip().strip("/")
    root = _shared_models()
    if root is None or not repository:
        return False
    try:
        export = root / "export" / "ms" / repository / "current"
        return export.is_dir() and any(export.glob("*.gguf"))
    except OSError:
        return False


def _import_pushed(model_id: str, paths: dict[str, Path]) -> None:
    """Import verified weights in the background; /health reports the result."""
    logger.info("importing pushed weights for %s", model_id)
    import_transferred(_settings(), paths)


_transfers = WeightTransfers(
    Path(get_settings().ocr_weight_transfer_root or "/data/weight-transfers"),
    shared_root=_shared_models(),
    on_verified=_import_pushed,
)
app.include_router(transfer_routes(_transfers))


def _deployment_config() -> dict:
    encoded = os.environ.get("V_SCHEDULER_BACKEND_CONFIG_B64")
    if not encoded:
        return {}
    try:
        config = json.loads(base64.b64decode(encoded, validate=True))
    except (ValueError, TypeError):
        logger.warning("ignoring invalid V_SCHEDULER_BACKEND_CONFIG_B64")
        return {}
    return config if isinstance(config, dict) else {}


def deployed_worker() -> FastAPI | None:
    """Return the worker app when V-Scheduler deployed this container as one.

    V-Scheduler injects ``V_SCHEDULER_BACKEND_CONFIG_B64`` into every backend
    deployment. Image Studio uses the same handshake; reusing it keeps the
    deployment payload identical (``config.mode`` selects the worker surface).
    """
    config = _deployment_config()
    if config.get("mode") != WORKER_MODE:
        return None
    if config.get("endpoint_key"):
        get_settings().v_lens_worker_endpoint_key = str(config["endpoint_key"])
    return app


def _settings():
    settings = get_settings()
    config = _deployment_config()
    # A worker gets its model name from the same GGUF repository the GPU
    # profile uses. Setting it here keeps a bare `docker run` of the GPU image
    # functional without extra operator flags.
    if not (settings.ocr_model_repo or "").strip():
        settings.ocr_model_repo = DEFAULT_WORKER_MODEL_REPO
    if config.get("model_hub_url"):
        settings.ocr_model_hub_url = str(config["model_hub_url"])
    if config.get("model_root"):
        settings.ocr_model_shared_root = str(config["model_root"])
    if config.get("model_source_url"):
        settings.v_lens_worker_model_source_url = str(config["model_source_url"])
    if config.get("model_source_key"):
        settings.v_lens_worker_endpoint_key = str(config["model_source_key"])
    if isinstance(config.get("ocr_model_name"), str) and config["ocr_model_name"].strip():
        # The main node derives catalog model ids from this name; the worker
        # must register the same name in its local ollama.
        settings.ocr_model_name = config["ocr_model_name"].strip()
    if isinstance(config.get("ocr_model_repo"), str) and config["ocr_model_repo"].strip():
        # Keeps the shared-mount check and the default pull path on the same
        # repository the main node uses.
        settings.ocr_model_repo = config["ocr_model_repo"].strip()
    # A scheduler deployment has no route to the main node's model hub, so it
    # waits for the main node to push weights over the weight channel.
    if config.get("mode") == WORKER_MODE:
        settings.ocr_model_transport = str(config.get("model_transport") or "push")
    # V-Scheduler backend deployments mount the shared model hub at
    # /modelhub-shared (Image Studio's convention); the compose GPU profile
    # mounts it at /modelhub. Accept either.
    if not Path(settings.ocr_model_shared_root or "/modelhub").is_dir() and Path(
        "/modelhub-shared"
    ).is_dir():
        settings.ocr_model_shared_root = "/modelhub-shared"
    return settings


@app.on_event("startup")
async def startup() -> None:
    schedule_model_provisioning(_settings())


async def _model_ready(settings) -> bool:
    wanted = model_name(settings)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"{ollama_api_url(settings)}/api/tags")
            response.raise_for_status()
    except httpx.HTTPError:
        return False
    for entry in (response.json() or {}).get("models") or []:
        name = str((entry or {}).get("name") or "").split(":", 1)[0]
        if name == wanted:
            return True
    return False


@app.get("/health")
async def health() -> JSONResponse:
    settings = _settings()
    ready = await _model_ready(settings)
    state = snapshot()
    body = {
        "status": "ok",
        "mode": "worker",
        "model": model_name(settings),
        "model_ready": ready,
        "provisioning": state,
        # The main node skips the weight push when this node already shares the
        # model storage (local/nfs transport).
        "shared_model": _shared_model_ready(settings),
    }
    # Keep the endpoint reachable while weights are still importing so the main
    # node can show progress instead of treating the worker as down.
    return JSONResponse(body)


@app.get("/ready")
async def ready() -> JSONResponse:
    settings = _settings()
    is_ready = await _model_ready(settings)
    return JSONResponse(
        {"ready": is_ready, "model": model_name(settings)},
        status_code=200 if is_ready else 503,
    )


@app.get("/scheduler/model-hub", dependencies=[Depends(require_worker_channel)])
async def scheduler_model_hub() -> JSONResponse:
    """Report whether this node already shares the model export.

    The scheduler probes the weight channel through Image Studio's route; a
    404 here would make the channel look unavailable and block the transfer.
    """
    settings = _settings()
    return JSONResponse(
        {"state": "ready" if _shared_model_ready(settings) else "unavailable"}
    )


@app.get("/scheduler/capabilities")
async def scheduler_capabilities(request: Request) -> JSONResponse:
    """Report worker abilities to V-Scheduler (Image Studio's handshake).

    Same shape as Image Studio's ``/scheduler/capabilities``: a protocol
    version plus what this worker can execute, protected by the channel
    credential so only the scheduler and the main node can read it.
    """
    if not _authorized(request):
        return JSONResponse({"detail": "WORKER_UNAUTHORIZED"}, status_code=401)
    settings = _settings()
    return JSONResponse(
        {
            "protocol_version": 1,
            "mode": WORKER_MODE,
            "model": model_name(settings),
            "model_ready": await _model_ready(settings),
            "tasks": ["ocr"],
            "preemption_modes": [],
        }
    )


def _authorized(request: Request) -> bool:
    """Bearer check shared by the OCR proxy and scheduler-facing surface.

    ``endpoint_key`` is the credential the main node embeds in the deployment
    config; ``V_SCHEDULER_BACKEND_CHANNEL_TOKEN`` is the channel credential
    V-Scheduler injects for its own calls (Image Studio's convention). Either
    one grants access; without both configured the worker stays open so a bare
    ``docker run`` keeps working.
    """
    settings = _settings()
    expected = (settings.v_lens_worker_endpoint_key or "").strip()
    if not expected:
        expected = str(_deployment_config().get("endpoint_key") or "").strip()
    channel = os.environ.get("V_SCHEDULER_BACKEND_CHANNEL_TOKEN", "").strip()
    if not expected and not channel:
        return True
    header = request.headers.get("Authorization", "")
    return bool(header) and header in (f"Bearer {expected}", f"Bearer {channel}")


def _forward_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key in ("content-type", "accept"):
        value = request.headers.get(key)
        if value:
            headers[key] = value
    return headers


def _response_headers(response: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key in ("content-type", "cache-control"):
        value = response.headers.get(key)
        if value:
            headers[key] = value
    return headers


async def _stream(response: httpx.Response) -> AsyncIterator[bytes]:
    async for chunk in response.aiter_raw():
        yield chunk


def _rewrite_model(body: bytes, request: Request, settings) -> bytes:
    """Map the catalog model id onto the local ollama name.

    The main node registers this worker under the V-Lens OCR model id
    (``manual/v-lens-ocr`` or ``manual/paddleocr-vl`` while the local ollama
    serves ``paddleocr-vl``). Forwarding the catalog id unchanged would make
    ollama answer "model not found".
    """
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if content_type != "application/json":
        return body
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return body
    wanted = (settings.ocr_model_name or "").strip()
    if not wanted or not isinstance(payload, dict) or "model" not in payload:
        return body
    payload["model"] = wanted
    return json.dumps(payload).encode()


@app.api_route(
    "/v1/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def proxy_v1(path: str, request: Request):
    if not _authorized(request):
        return JSONResponse({"detail": "WORKER_UNAUTHORIZED"}, status_code=401)

    settings = _settings()
    url = f"{ollama_api_url(settings)}/v1/{path}"
    body = _rewrite_model(await request.body(), request, settings)
    client = httpx.AsyncClient(timeout=_PROXY_TIMEOUT_SECONDS)
    try:
        upstream = await client.send(
            client.build_request(
                request.method,
                url,
                headers=_forward_headers(request),
                content=body,
                params=request.query_params,
            ),
            stream=True,
        )
    except httpx.HTTPError:
        await client.aclose()
        return JSONResponse({"detail": "OLLAMA_UNREACHABLE"}, status_code=502)

    if upstream.headers.get("content-type", "").startswith("text/event-stream"):
        return StreamingResponse(
            _stream(upstream),
            status_code=upstream.status_code,
            headers=_response_headers(upstream),
            background=BackgroundTask(_close, upstream, client),
        )

    content = await upstream.aread()
    headers = _response_headers(upstream)
    status_code = upstream.status_code
    await upstream.aclose()
    await client.aclose()
    return Response(content=content, status_code=status_code, headers=headers)


async def _close(response: httpx.Response, client: httpx.AsyncClient) -> None:
    await response.aclose()
    await client.aclose()
