"""OCR instance layer: every ``(model, node)`` pair is one replica.

Auto v1 routed over local models only.  The fleet extends the candidate pool
with running worker nodes: a node alias (``manual/<model>--<node>``) already
addresses one replica, and V-Scheduler routes the alias to its node.  Routing
itself stays pure (``ocr_router``); this module owns the only mutable state —
per-instance cooldowns after failures — and classifies errors so each failure
type takes its own path:

- ``auth``         401/403: never retried, never degraded, raised as-is.
- ``misconfigured`` 404/400/422: instance parked for a long cooldown.
- ``busy``         409/429: short cooldown, capacity is not unavailability.
- ``failover``     timeout / connection / 5xx: one retry on a sibling replica
                   of the same base model, then the normal degradation chain.

Cooldown expiry re-allows the instance on its own; a further failure simply
doubles the backoff, so a dead node is hit at most once per backoff window
without a probe daemon.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Optional

import httpx

from app.config import Settings, get_settings
from app.services import ocr_local
from app.services.ocr_catalog import CATALOG
from app.services.ocr_local import LocalModel

logger = logging.getLogger(__name__)

SOURCE_NODE = "node"
_COOLDOWN_BASE_SECONDS = 30.0
_COOLDOWN_MAX_SECONDS = 600.0
_REFRESH_SECONDS = 15.0


class OcrAuthError(RuntimeError):
    """V-Scheduler rejected the credential; degradation would hide the cause."""


def classify_failure(exc: Exception) -> str:
    """Map one gateway failure to its routing kind."""
    if isinstance(exc, OcrAuthError):
        return "auth"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            return "auth"
        if status in (400, 404, 422):
            return "misconfigured"
        if status in (409, 429):
            return "busy"
        return "failover"
    if isinstance(exc, httpx.HTTPError):
        return "failover"
    return "failover"


# ---- cooldown state (the only mutable routing state in the process) ----

_lock = threading.Lock()
# alias -> (kind, failures, until_monotonic)
_cooldown: dict[str, tuple[str, int, float]] = {}
# Model ids already reported as missing from the catalog, so a stale directory
# does not log the same line on every refresh.
_unknown_aliases: set[str] = set()


def _backoff(failures: int) -> float:
    return min(_COOLDOWN_BASE_SECONDS * (2 ** (failures - 1)), _COOLDOWN_MAX_SECONDS)


def mark_failed(alias: str, kind: str) -> None:
    """Put one instance into cooldown; repeat failures double the backoff."""
    now = time.monotonic()
    with _lock:
        failures = 0
        if alias in _cooldown:
            failures = _cooldown[alias][1]
        failures += 1
        until = now + _backoff(failures)
        _cooldown[alias] = (kind, failures, until)
    logger.warning("OCR instance %s failed (%s), cooldown %.0fs", alias, kind, until - now)


def in_cooldown(alias: str) -> bool:
    now = time.monotonic()
    with _lock:
        entry = _cooldown.get(alias)
        return bool(entry and now < entry[2])


def cooldown_snapshot() -> dict[str, dict]:
    now = time.monotonic()
    with _lock:
        return {
            alias: {
                "kind": kind,
                "failures": failures,
                "remaining_seconds": round(until - now, 1),
            }
            for alias, (kind, failures, until) in _cooldown.items()
            if now < until
        }


def clear() -> None:
    """Test hook: drop all cooldown state."""
    with _lock:
        _cooldown.clear()
        _unknown_aliases.clear()


# ---- instance directory ----

_rows_lock = threading.Lock()
_rows_cache: tuple[float, list[dict]] = (0.0, [])


def base_model_of(alias: str) -> str:
    """``manual/glm-ocr--node-a`` and ``manual/glm-ocr`` name the same model."""
    suffix = alias.split("/", 1)[1] if alias.startswith("manual/") else alias
    return suffix.split("--", 1)[0].strip()


def catalog_meta(alias: str):
    base = base_model_of(alias)
    for meta in CATALOG.values():
        if base in (meta.local_model_id, meta.id, meta.native):
            return meta
    return None


async def refresh(settings: Settings | None = None) -> None:
    """Pull the running OCR worker rows into the sync-readable cache."""
    global _rows_cache
    settings = settings or get_settings()
    # Imported lazily: routers may import services, never the reverse.
    from app.routers.nodes import available_ocr_nodes

    try:
        payload = await available_ocr_nodes()
        rows = payload.get("nodes") or []
    except Exception as exc:  # noqa: BLE001 - keep the last known fleet
        logger.warning("OCR fleet refresh failed: %s", exc)
        return
    with _rows_lock:
        _rows_cache = (time.monotonic(), rows)


async def reconcile() -> None:
    """Keep the instance directory fresh while the app runs."""
    while True:
        await refresh()
        await asyncio.sleep(_REFRESH_SECONDS)


def _cached_rows(settings: Settings) -> list[dict]:
    with _rows_lock:
        expires, rows = _rows_cache
    if rows or time.monotonic() < expires:
        return rows
    return rows


def _node_instance(row: dict, settings: Settings) -> Optional[LocalModel]:
    """One node replica, but only when that node actually serves a known model.

    A running node is not a model: without a catalog entry we do not know its
    tier or its capabilities, and assuming "standard / printed" would route
    work to a node that cannot run it.  Unknown or missing model ids are
    skipped instead.
    """
    alias = (row.get("model_id") or "").strip()
    if not alias or in_cooldown(alias):
        return None
    meta = catalog_meta(alias)
    if meta is None:
        if alias not in _unknown_aliases:
            _unknown_aliases.add(alias)
            logger.warning("OCR node model %s is not in the catalog; skipped", alias)
        return None
    return LocalModel(
        model_id=meta.id,
        name=row.get("node_name") or meta.name,
        role=meta.role,
        capabilities=meta.capabilities,
        vram_gb=meta.vram_gb,
        scheduler_model=alias,
        ready=True,
        hot=ocr_local._is_hot(alias),
        source=SOURCE_NODE,
        node=row.get("node_name") or "",
    )


def instances(
    settings: Settings | None = None, rows: list[dict] | None = None
) -> list[LocalModel]:
    """Local models plus every running worker node, ready for ``ocr_router``.

    Both are returned: the host models are the fallback that makes an empty
    fleet still work, and ``ocr_router`` orders node replicas ahead of the host
    within a tier so the fleet is used when it exists.  Aliases already served
    by a local candidate are not duplicated, and instances in cooldown are
    skipped so a dead node is not re-picked every request.
    """
    settings = settings or get_settings()
    models = list(ocr_local.local_models(settings))
    served = {model.scheduler_model for model in models}
    rows = rows if rows is not None else _cached_rows(settings)
    for row in rows:
        candidate = _node_instance(row, settings)
        if candidate is None or candidate.scheduler_model in served or ocr_local.is_ocr_router_model(candidate.scheduler_model):
            continue
        models.append(candidate)
        served.add(candidate.scheduler_model)
    return models


def next_sibling(
    alias: str, settings: Settings | None = None, rows: list[dict] | None = None
) -> Optional[str]:
    """Another ready replica of the same base model, for D0 failover."""
    settings = settings or get_settings()
    base = base_model_of(alias)
    for model in instances(settings, rows=rows):
        scheduler = model.scheduler_model or ""
        if scheduler == alias or base_model_of(scheduler) != base:
            continue
        return scheduler
    return None


__all__ = [
    "OcrAuthError",
    "SOURCE_NODE",
    "catalog_meta",
    "classify_failure",
    "clear",
    "cooldown_snapshot",
    "in_cooldown",
    "instances",
    "mark_failed",
    "next_sibling",
    "reconcile",
    "refresh",
]
