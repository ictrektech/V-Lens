"""Async model registry with in-memory TTL caching and static preset fallback."""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import Any, Optional

import httpx

from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_PRESETS,
    resolve_provider_id,
)

logger = logging.getLogger(__name__)

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
OPENROUTER_TIMEOUT_SECONDS = 4.0
V_SCHEDULER_TIMEOUT_SECONDS = 5.0
CACHE_TTL_SECONDS = 600.0  # 10 minutes
NEGATIVE_CACHE_TTL_SECONDS = 60.0  # 60 seconds backoff after upstream failure

# In-memory TTL cache using monotonic timestamps (positive + negative)
_models_cache: dict[str, Any] = {
    "data": None,
    "fetched_at": None,
    "failed_at": None,
}
_fetch_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)

# Providers that benefit from dynamic OpenRouter catalog lookups.
# Anthropic native endpoints use dated/native IDs (e.g. claude-sonnet-4-20250514) that differ from
# OpenRouter slugs (e.g. anthropic/claude-haiku-4.5), so native "anthropic" stays on verified presets.
_OPENROUTER_PREFIXES: dict[str, tuple[str, ...]] = {
    "openai": ("openai/",),
    "google": ("google/",),
}


def clear_models_cache() -> None:
    """Clear the in-memory OpenRouter models cache (positive and negative entries)."""
    _models_cache["data"] = None
    _models_cache["fetched_at"] = None
    _models_cache["failed_at"] = None
    _fetch_locks.clear()


def _get_fetch_lock() -> asyncio.Lock:
    """Return a per-event-loop asyncio.Lock for single-flight OpenRouter fetches."""
    loop = asyncio.get_running_loop()
    lock = _fetch_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _fetch_locks[loop] = lock
    return lock


def _read_cache(now: float, *, force_refresh: bool) -> Optional[list[dict[str, Any]]]:
    """Read positive or negative cache entry if still within TTL; return None on miss."""
    if force_refresh:
        return None

    cached_data = _models_cache["data"]
    fetched_at = _models_cache["fetched_at"]
    if (
        cached_data is not None
        and fetched_at is not None
        and (now - fetched_at) < CACHE_TTL_SECONDS
    ):
        return cached_data

    failed_at = _models_cache["failed_at"]
    if failed_at is not None and (now - failed_at) < NEGATIVE_CACHE_TTL_SECONDS:
        return cached_data or []

    return None


async def _fetch_models_from_openrouter_async() -> list[dict[str, Any]]:
    """Fetch and validate model catalog from OpenRouter within a total deadline."""

    async def _do_fetch() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=OPENROUTER_TIMEOUT_SECONDS) as client:
            response = await client.get(OPENROUTER_MODELS_URL)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                return []
            data = payload.get("data", [])
            if not isinstance(data, list):
                return []
            return [
                item
                for item in data
                if isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and item["id"].strip()
            ]

    try:
        return await asyncio.wait_for(_do_fetch(), timeout=OPENROUTER_TIMEOUT_SECONDS)
    except (httpx.TimeoutException, asyncio.TimeoutError):
        logger.warning("OpenRouter models API request timed out after %.1fs", OPENROUTER_TIMEOUT_SECONDS)
        return []
    except httpx.HTTPStatusError as e:
        logger.warning("OpenRouter models API returned HTTP %s", e.response.status_code)
        return []
    except Exception as e:
        logger.warning("Failed to fetch models from OpenRouter: %s", e)
        return []


# Platform-owned model kinds that are irrelevant to invoice parsing. The
# management catalog classifies models properly, so no name guessing is needed.
_EXCLUDED_V_SCHEDULER_KINDS = {"embedding", "rerank", "tts", "asr", "unknown"}


def _models_from_scheduler_catalog(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map the management catalog (kind/capabilities/endpoints) to UI models.

    The gateway decides /v1/ocr routing from the declared endpoints, so the UI
    must group on exactly those fields: a model is OCR-capable only when its
    entry declares the "ocr" endpoint/capability. Auto-discovered chat models
    (e.g. paddleocr-vl:latest from the ollama pool) stay out of the OCR group.
    """
    models: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind in _EXCLUDED_V_SCHEDULER_KINDS:
            continue
        if kind != "chat":
            capabilities_set = {str(c).strip().lower() for c in item.get("capabilities") or []}
            endpoints_set = {str(e).strip().lower() for e in item.get("endpoints") or []}
            if "ocr" not in capabilities_set and "ocr" not in endpoints_set:
                continue
        capabilities = {str(c).strip().lower() for c in item.get("capabilities") or []}
        endpoints = {str(e).strip().lower() for e in item.get("endpoints") or []}
        model_id = str(item.get("qualified") or item.get("id") or item.get("name") or "").strip()
        if not model_id:
            continue
        models.append(
            {
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "vision": "vision" in capabilities or "vision" in endpoints,
                "ocr": "ocr" in capabilities or "ocr" in endpoints,
                "owned_by": item.get("owned_by"),
                "context_length": None,
                "pricing": None,
            }
        )
    return models


async def _fetch_scheduler_catalog() -> Optional[list[dict[str, Any]]]:
    """Fetch the enriched management catalog; None when unavailable."""
    from app.services import scheduler_admin

    catalog = await scheduler_admin.request(
        "GET", "models", base=scheduler_admin.gateway_base()
    )
    entries = catalog.get("models") if isinstance(catalog, dict) else catalog
    if not isinstance(entries, list):
        return None
    return _models_from_scheduler_catalog(entries)


async def fetch_v_scheduler_models(base_url: str, token: str) -> list[dict[str, Any]]:
    """Fetch models from the V-Scheduler catalog.

    Prefers the management catalog (/api/v1/models) which declares
    kind/capabilities/endpoints, so UI grouping reflects what the gateway can
    actually route. Falls back to the OpenAI-compatible /v1/models listing
    (name-based guessing) when the management API is unavailable.
    """
    try:
        catalog_models = await _fetch_scheduler_catalog()
    except Exception as exc:  # no admin token / scheduler unreachable in dev
        catalog_models = None
        logger.warning("Scheduler catalog fetch failed, falling back to /v1/models: %s", exc)
    if catalog_models:
        return catalog_models

    url = f"{base_url.strip().rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(timeout=V_SCHEDULER_TIMEOUT_SECONDS) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()

    raw_models = payload.get("data") if isinstance(payload, dict) else None
    if raw_models is None and isinstance(payload, dict):
        raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return []

    models: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("name") or "").strip()
        if not model_id:
            continue
        lowered = model_id.lower()
        is_ocr = any(key in lowered for key in ("ocr", "pp-ocr", "paddle"))
        is_vision = is_ocr or any(
            key in lowered for key in ("vl", "vision", "image", "multimodal")
        )
        models.append(
            {
                "id": model_id,
                "name": str(item.get("name") or model_id),
                "vision": is_vision,
                "ocr": is_ocr,
                "owned_by": item.get("owned_by"),
                "context_length": None,
                "pricing": None,
            }
        )
    return models


async def get_available_models_async(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Return OpenRouter models with TTL caching, negative caching, and single-flight coalescing."""
    cached = _read_cache(time.monotonic(), force_refresh=force_refresh)
    if cached is not None:
        return cached

    async with _get_fetch_lock():
        # Re-check cache after acquiring lock so concurrent callers share one in-flight fetch
        cached = _read_cache(time.monotonic(), force_refresh=force_refresh)
        if cached is not None:
            return cached

        models = await _fetch_models_from_openrouter_async()
        finished_at = time.monotonic()
        if models:
            _models_cache["data"] = models
            _models_cache["fetched_at"] = finished_at
            _models_cache["failed_at"] = None
            return models

        # Record failure timestamp for short negative-cache backoff
        _models_cache["failed_at"] = finished_at
        return _models_cache["data"] or []


def format_model_for_api(model: dict[str, Any], strip_prefix: Optional[str] = None) -> dict[str, Any]:
    """Format an OpenRouter model entry for the API response."""
    input_modalities = model.get("architecture", {}).get("input_modalities", [])
    raw_id = str(model.get("id", ""))
    model_id = raw_id
    if strip_prefix and raw_id.startswith(strip_prefix):
        model_id = raw_id[len(strip_prefix):]

    return {
        "id": model_id,
        "name": model.get("name", model_id),
        "vision": "image" in input_modalities,
        "context_length": model.get("context_length"),
        "pricing": {
            "prompt": model.get("pricing", {}).get("prompt"),
            "completion": model.get("pricing", {}).get("completion"),
        },
    }


def _static_preset_models(provider_id: str, vision_only: bool = False) -> list[dict[str, Any]]:
    preset = PRESET_BY_ID.get(resolve_provider_id(provider_id))
    if not preset:
        return []
    models = [dict(m) for m in preset.models]
    if vision_only:
        models = [m for m in models if m.get("vision", False)]
    return models


async def get_models_with_fallback_async(
    provider: str,
    vision_only: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Return ``(models, source)`` asynchronously, falling back cleanly to static presets."""
    canonical = resolve_provider_id(provider)

    # Domestic, custom, and native Anthropic providers use verified static preset lists directly
    if canonical not in ("openrouter", "openai", "google"):
        return _static_preset_models(canonical, vision_only=vision_only), "fallback"

    catalog = await get_available_models_async()
    if catalog:
        formatted: list[dict[str, Any]] = []
        if canonical == "openrouter":
            for item in catalog:
                entry = format_model_for_api(item)
                if not vision_only or entry["vision"]:
                    formatted.append(entry)
        else:
            prefixes = _OPENROUTER_PREFIXES.get(canonical, ())
            for item in catalog:
                raw_id = str(item.get("id", ""))
                matched_prefix = next((p for p in prefixes if raw_id.startswith(p)), None)
                if matched_prefix is None:
                    continue
                entry = format_model_for_api(item, strip_prefix=matched_prefix)
                if not vision_only or entry["vision"]:
                    formatted.append(entry)

        if formatted:
            return formatted, "openrouter"

    return _static_preset_models(canonical, vision_only=vision_only), "fallback"


async def get_all_models_with_fallback_async(
    vision_only: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Return models for all configured presets."""
    all_models: list[dict[str, Any]] = []
    used_openrouter = False
    for preset in PROVIDER_PRESETS:
        models, source = await get_models_with_fallback_async(preset.id, vision_only=vision_only)
        all_models.extend(models)
        if source == "openrouter":
            used_openrouter = True
    return all_models, ("openrouter" if used_openrouter else "fallback")


# Backward-compatible synchronous static fallback helper
def get_models_with_fallback(
    provider: str,
    vision_only: bool = False,
) -> list[dict[str, Any]]:
    """Return static preset models synchronously (legacy compatibility helper)."""
    return _static_preset_models(provider, vision_only=vision_only)
