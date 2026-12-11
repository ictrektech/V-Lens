"""VOS identity resolution for the V-Lens backend.

Mirrors the proven implementations in v-office (`server/main.py`, `current_username`)
and v-harness (`gateway/vos-auth.mjs`):

* the same-origin iframe gets an application access token through the VOS OIDC
  fastpath (PKCE) and sends it as ``Authorization: Bearer <token>``;
* the backend verifies that token against the VOS ``/v1000/oauth2/userinfo``
  endpoint and uses the resolved username as the tenant key;
* the token is never persisted, logged, or returned to the client.

``VOS_MODE=false`` keeps the standalone/local behaviour: every request resolves to
the ``local`` tenant, so the existing single-user deployment keeps working.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import or_

from app.config import get_settings

logger = logging.getLogger(__name__)

LOCAL_USER = "local"

# Usernames become tenant keys and part of demo fixture ids, so keep a
# conservative charset. VOS login names only use ASCII letters, digits and ._-.
_USERNAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_USERNAME_MAX_LEN = 64
_USERINFO_TIMEOUT_SECONDS = 10.0
USERNAME_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_ENTRIES = 1024

_client: Optional[httpx.AsyncClient] = None
_cache: dict[str, tuple[str, float]] = {}
_lock = asyncio.Lock()


def _http_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=_USERINFO_TIMEOUT_SECONDS)
    return _client


def _claims(payload: dict) -> dict:
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def _extract_username(payload: dict) -> str:
    # VOS answers HTTP 200 even for invalid tokens and puts a ResultBody error
    # envelope in the body, so the status code alone is not enough.
    code = payload.get("code")
    if isinstance(code, int) and code != 0:
        logger.warning("VOS userinfo rejected token: code=%s msg=%s", code, payload.get("msg"))
        raise HTTPException(status_code=401, detail="invalid VOS token")

    claims = _claims(payload)
    raw = claims.get("preferred_username") or claims.get("sub") or ""
    username = _USERNAME_SAFE_RE.sub("_", str(raw))[:_USERNAME_MAX_LEN].strip("._")
    if not username:
        logger.warning("VOS userinfo has no usable identity; claims=%s", list(claims)[:8])
        raise HTTPException(status_code=401, detail="username not resolvable")
    # A service token uses the app id for both sub and username. Reject it so an
    # application credential can never impersonate a user tenant.
    if str(claims.get("sub") or "") == str(claims.get("preferred_username") or ""):
        raise HTTPException(status_code=401, detail="not a VOS user token")
    return username


async def _resolve_identity(token: str) -> tuple[str, dict]:
    """Return the verified VOS username and its userinfo claims."""
    url = get_settings().get_vos_userinfo_url()
    try:
        response = await _http_client().get(
            url, headers={"Authorization": f"Bearer {token}"}
        )
    except httpx.HTTPError as exc:
        logger.warning("VOS userinfo request failed: %s", exc)
        raise HTTPException(status_code=502, detail="VOS userinfo unreachable") from exc

    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="invalid VOS token")
    try:
        payload = response.json() if response.content else {}
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="invalid VOS token") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="invalid VOS token")

    username = _extract_username(payload)
    claims = _claims(payload)
    logger.info("resolved VOS identity user=%s sub=%s", username, claims.get("sub"))
    return username, claims


async def _resolve_username(token: str) -> str:
    username, _ = await _resolve_identity(token)
    return username


async def current_user(request: Request) -> str:
    """FastAPI dependency returning the tenant key for this request."""
    if not get_settings().vos_mode:
        return LOCAL_USER

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = header[len("Bearer ") :].strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing bearer token")

    now = time.monotonic()
    cached = _cache.get(token)
    if cached and cached[1] > now:
        return cached[0]

    async with _lock:
        cached = _cache.get(token)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        username = await _resolve_username(token)
        _cache[token] = (username, time.monotonic() + USERNAME_CACHE_TTL_SECONDS)
        if len(_cache) > _CACHE_MAX_ENTRIES:
            oldest = min(_cache, key=lambda key: _cache[key][1])
            _cache.pop(oldest, None)
        return username


async def require_admin(request: Request) -> str:
    """FastAPI dependency for platform administrator endpoints.

    Mirrors Image Studio's ``require_compute_admin``: the caller must present a
    real VOS user token whose userinfo carries ``role_code=system_admin``.
    Standalone mode has no VOS portal, so the local operator is the admin.
    """
    if not get_settings().vos_mode:
        return LOCAL_USER

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="ADMIN_LOGIN_REQUIRED")
    token = header[len("Bearer ") :].strip()
    if not token:
        raise HTTPException(status_code=401, detail="ADMIN_LOGIN_REQUIRED")

    username, claims = await _resolve_identity(token)
    enabled = claims.get("enable") in (1, True)
    deleted = claims.get("delete") in (1, True)
    if claims.get("role_code") != "system_admin" or not enabled or deleted:
        raise HTTPException(status_code=403, detail="ADMIN_REQUIRED")
    return username


async def is_admin_request(request: Request) -> bool:
    """Non-raising admin probe for endpoints that serve both roles.

    Standalone mode has no VOS portal; the local operator is the admin.
    """
    if not get_settings().vos_mode:
        return True
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    token = header[len("Bearer ") :].strip()
    if not token:
        return False
    try:
        _, claims = await _resolve_identity(token)
    except Exception:
        return False
    enabled = claims.get("enable") in (1, True)
    deleted = claims.get("delete") in (1, True)
    return claims.get("role_code") == "system_admin" and enabled and not deleted


def tenant_filter(model, user: str):
    """SQL predicate for a tenant.

    Rows written before VOS identity existed have no tenant and belong to the
    standalone ``local`` deployment; the startup migration backfills them, and
    this predicate keeps freshly created databases (and unit tests) consistent.
    """
    column = model.user_id
    if user == LOCAL_USER:
        return or_(column == user, column.is_(None))
    return column == user


def reset_user_cache() -> None:
    """Test helper: drop cached token -> username mappings."""
    _cache.clear()
