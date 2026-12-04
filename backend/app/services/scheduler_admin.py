"""V-Scheduler management API used by the admin node page.

V-Lens already talks to the scheduler's inference gateway with the caller's VOS
token. An optional app-scoped identity handles backend deployments. Gateway
catalog writes and legacy deployment-policy changes use the platform admin context.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from fastapi import HTTPException

from app.config import get_settings
from app.services.vos_token import read_context_token

_MANAGEMENT_TIMEOUT_SECONDS = 30.0
_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{1,95}")


class SchedulerError(HTTPException):
    """Scheduler rejection. `detail` stays the error code; `extras` keeps the
    raw scheduler body fields (msg / request_id) for diagnostics."""

    def __init__(self, status_code: int, detail: str, extras: dict | None = None):
        super().__init__(status_code=status_code, detail=detail)
        self.extras = extras or {}


def _origin(settings=None) -> str:
    settings = settings or get_settings()
    base = (settings.v_scheduler_base_url or "").strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="SCHEDULER_UNAVAILABLE")
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[: -len("/v1")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def management_base(settings=None) -> str:
    """Node / deployment management root exposed by V-Scheduler."""
    return _origin(settings) + "/scheduler/api/v1"


def gateway_base(settings=None) -> str:
    """Gateway root that owns OCR upstreams and model routing."""
    return _origin(settings) + "/api/v1"


def admin_token() -> str:
    token = read_context_token()
    if not token:
        raise HTTPException(
            status_code=503, detail="SCHEDULER_ADMIN_TOKEN_UNAVAILABLE"
        )
    return token


async def request(
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    base: str | None = None,
    timeout: float = _MANAGEMENT_TIMEOUT_SECONDS,
    token: str = "",
) -> dict:
    base = base or management_base()
    url = f"{base}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token or admin_token()}"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method, url, headers=headers, json=payload
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503, detail="SCHEDULER_UNAVAILABLE"
        ) from exc

    return _data(response)


async def upload(
    path: str,
    content: bytes,
    *,
    params: dict | None = None,
    timeout: float = _MANAGEMENT_TIMEOUT_SECONDS,
) -> dict:
    """PUT one binary chunk (scheduler weight channel, max 1 MiB)."""
    url = f"{management_base()}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {admin_token()}",
        "Content-Type": "application/octet-stream",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.put(
                url, headers=headers, params=params, content=content
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503, detail="SCHEDULER_UNAVAILABLE"
        ) from exc
    return _data(response)


def _data(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=503, detail="SCHEDULER_INVALID_RESPONSE"
        ) from exc

    if response.is_error:
        code = body.get("code") if isinstance(body, dict) else None
        detail = code if isinstance(code, str) and _CODE_RE.fullmatch(code) else ""
        if detail:
            extras = {
                key: value for key, value in body.items()
                if key not in {"code", "data"}
            }
            raise SchedulerError(response.status_code, detail, extras)
        raise HTTPException(
            status_code=response.status_code, detail="SCHEDULER_REJECTED"
        )
    if not isinstance(body, dict):
        raise HTTPException(status_code=503, detail="SCHEDULER_INVALID_RESPONSE")
    if body.get("code") == "OK" and isinstance(body.get("data"), (dict, list)):
        return body["data"]
    return body


async def _deployment_request(method: str, path: str, payload: dict | None = None) -> dict:
    token = get_settings().v_lens_scheduler_service_token.strip()
    if token and method == "POST" and path == "backend-deployments" and payload:
        payload = {key: value for key, value in payload.items() if key != "app_id"}
    return await request(method, path, payload, token=token)


async def list_nodes() -> dict:
    return await request("GET", "managed-nodes")


async def deployment_access(app_id: str) -> dict:
    return await request("GET", f"backend-deployment-access/{quote(app_id, safe='')}")


async def list_deployments() -> dict:
    return await _deployment_request("GET", "backend-deployments")


async def get_deployment(deployment_id: str) -> dict:
    return await _deployment_request(
        "GET", f"backend-deployments/{quote(deployment_id, safe='')}"
    )


async def create_deployment(payload: dict) -> dict:
    return await _deployment_request("POST", "backend-deployments", payload)


async def delete_deployment(deployment_id: str) -> dict:
    return await _deployment_request(
        "DELETE", f"backend-deployments/{quote(deployment_id, safe='')}"
    )


async def change_deployment(deployment_id: str, action: str) -> dict:
    """Start or stop a backend deployment (V-Scheduler lifecycle action)."""
    if action not in ("start", "stop"):
        raise ValueError("unsupported deployment action")
    return await _deployment_request(
        "POST",
        f"backend-deployments/{quote(deployment_id, safe='')}/{action}",
    )


async def list_upstreams() -> list[dict]:
    body = await request("GET", "upstreams", base=gateway_base())
    rows = body.get("upstreams") if isinstance(body, dict) else None
    return rows if isinstance(rows, list) else []


async def create_upstream(payload: dict) -> dict:
    return await request("POST", "upstreams", payload, base=gateway_base())


async def update_upstream(upstream_id: str, payload: dict) -> dict:
    return await request(
        "PUT",
        f"upstreams/{quote(upstream_id, safe='')}",
        payload,
        base=gateway_base(),
    )


async def delete_upstream(upstream_id: str) -> dict:
    return await request(
        "DELETE",
        f"upstreams/{quote(upstream_id, safe='')}",
        base=gateway_base(),
    )


async def set_model_routing(model_id: str, direct: bool = True) -> dict:
    return await request(
        "PUT",
        "model-routing",
        {"model_id": model_id, "direct": direct},
        base=gateway_base(),
    )


def image_repository(image: str) -> str:
    image = image.partition("@")[0]
    last_colon = image.rfind(":")
    last_slash = image.rfind("/")
    return image[:last_colon] if last_colon > last_slash else image


async def ensure_deployment_access(
    app_id: str,
    target: dict,
    image: str,
) -> None:
    """Grant this app's deployment access to a target and image repository."""
    try:
        current = await deployment_access(app_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        current = {}
    targets = [
        {
            "kind": str(row.get("kind")),
            "id": str(row.get("id")),
            "profile": str(row.get("profile")),
        }
        for row in current.get("targets") or []
        if isinstance(row, dict)
    ]
    repositories = [str(row) for row in current.get("repositories") or []]
    target_known = any(
        row["kind"] == target["kind"] and row["id"] == target["id"] for row in targets
    )
    repository = image_repository(image)
    if target_known and repository in repositories:
        return
    await request(
        "PUT",
        f"backend-deployment-access/{quote(app_id, safe='')}",
        {
            "targets": targets if target_known else [*targets, target],
            "repositories": (
                repositories if repository in repositories else [*repositories, repository]
            ),
        },
    )


def image_for_profile(profile: str) -> str:
    """Resolve the worker image for a node profile."""
    settings = get_settings()
    for raw in (settings.v_lens_packaged_worker_images, settings.v_lens_worker_images):
        try:
            catalog = json.loads(raw)
        except ValueError:
            continue
        if isinstance(catalog, dict) and catalog:
            candidate = catalog.get(profile)
            return candidate.strip() if isinstance(candidate, str) else ""
    return settings.v_lens_worker_image.strip()
