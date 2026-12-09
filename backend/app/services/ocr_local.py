"""Discover the OCR models available on the machine running V-Lens.

The GPU profile serves OCR from the local ollama runtime, so "local" means the
models installed there.  Availability is probed from ollama's ``/api/tags`` with
a short cache; a failed probe degrades to the configured model instead of
making Auto unusable.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlsplit

import httpx

from app.config import Settings, get_settings
from app.services.ocr_catalog import BUNDLED_MODEL, CATALOG

logger = logging.getLogger(__name__)

BUNDLED_SCHEDULER_MODEL = BUNDLED_MODEL.id
REMOTE_SCHEDULER_MODEL = "remote-ocr-service"

_TAGS_TTL_SECONDS = 30.0
_TAGS_FAILURE_TTL_SECONDS = 5.0
_HOT_WINDOW_SECONDS = 90.0

_tags_lock = threading.Lock()
_tags_cache: tuple[float, set[str] | None] = (0.0, None)
_hot_lock = threading.Lock()
_hot: dict[str, float] = {}


@dataclass(frozen=True)
class LocalModel:
    model_id: str
    name: str
    role: str
    capabilities: frozenset[str]
    vram_gb: float
    scheduler_model: str | None
    ready: bool
    hot: bool
    source: str  # local | configured | bundled | remote | node
    node: str = ""  # worker node name when this model runs on a remote node


def is_ocr_router_model(model: str | None) -> bool:
    return (model or "").strip().rsplit("/", 1)[-1].lower() in {"auto", "v-lens-auto"}


def configured_model(settings: Settings) -> str:
    return (
        settings.v_scheduler_ocr_override_model
        or settings.v_scheduler_ocr_model
        or ""
    ).strip()


def _tag_present(tags: Iterable[str], tag: str) -> bool:
    if not tag:
        return False
    if tag in tags:
        return True
    # ollama reports ``name:latest``; accept the untagged spelling too.
    short = tag[:-len(":latest")] if tag.endswith(":latest") else f"{tag}:latest"
    return short in tags


def ollama_tags(settings: Settings | None = None, *, force: bool = False) -> set[str] | None:
    """Return installed ollama tags, or ``None`` when the local runtime is unreachable."""
    global _tags_cache
    settings = settings or get_settings()
    base = (settings.ocr_ollama_api_url or "").strip().rstrip("/")
    if not base:
        return None
    now = time.monotonic()
    with _tags_lock:
        expires, cached = _tags_cache
        if not force and now < expires:
            return cached
    try:
        with httpx.Client(timeout=2.0) as client:
            response = client.get(f"{base}/api/tags")
            response.raise_for_status()
            payload = response.json()
        tags = {
            str(row.get("name") or row.get("model") or "")
            for row in payload.get("models") or []
            if isinstance(row, dict)
        }
        ttl = _TAGS_TTL_SECONDS
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("Local ollama is unavailable at %s: %s", base, exc)
        tags = None
        ttl = _TAGS_FAILURE_TTL_SECONDS
    with _tags_lock:
        _tags_cache = (time.monotonic() + ttl, tags)
    return tags


def mark_used(scheduler_model: str | None) -> None:
    if not scheduler_model:
        return
    with _hot_lock:
        _hot[scheduler_model] = time.monotonic()
        if len(_hot) > 32:
            cutoff = time.monotonic() - _HOT_WINDOW_SECONDS
            for key, value in list(_hot.items()):
                if value < cutoff:
                    _hot.pop(key, None)


def _is_hot(scheduler_model: str | None) -> bool:
    if not scheduler_model:
        return False
    with _hot_lock:
        stamp = _hot.get(scheduler_model)
    return bool(stamp) and time.monotonic() - stamp < _HOT_WINDOW_SECONDS


def _same_runtime(left: str, right: str) -> bool:
    try:
        a, b = urlsplit(left), urlsplit(right)
    except ValueError:
        return False
    return bool(a.hostname) and a.hostname == b.hostname and a.port == b.port


def local_models(settings: Settings | None = None) -> list[LocalModel]:
    """Ready OCR candidates on this machine, ordered only by discovery.

    Routing order is decided by :mod:`ocr_router`; this function never guesses
    what is installed from configuration alone.
    """
    settings = settings or get_settings()

    if settings.ocr_service_url.strip():
        return [
            LocalModel(
                model_id=REMOTE_SCHEDULER_MODEL,
                name="远端 OCR 服务",
                role="fallback",
                capabilities=frozenset({"printed"}),
                vram_gb=0.0,
                scheduler_model=None,
                ready=True,
                hot=False,
                source="remote",
            )
        ]

    configured = configured_model(settings)
    if is_ocr_router_model(configured):
        configured = ""
    if not settings.ocr_uses_v_scheduler():
        return [
            LocalModel(
                model_id=BUNDLED_MODEL.id,
                name=BUNDLED_MODEL.name,
                role=BUNDLED_MODEL.role,
                capabilities=BUNDLED_MODEL.capabilities,
                vram_gb=BUNDLED_MODEL.vram_gb,
                scheduler_model=BUNDLED_SCHEDULER_MODEL,
                ready=True,
                hot=False,
                source="bundled",
            )
        ]

    # 只有 V-Lens 注册使用同一个 Ollama 时，已安装标签才有对应的网关别名。
    tags = (
        ollama_tags(settings)
        if _same_runtime(settings.v_scheduler_ocr_upstream_url, settings.ocr_ollama_api_url)
        else None
    )
    models: list[LocalModel] = []
    if tags is not None:
        for meta in CATALOG.values():
            if not meta.enabled or not _tag_present(tags, meta.local_tag):
                continue
            scheduler_model = f"manual/{meta.local_model_id}"
            models.append(
                LocalModel(
                    model_id=meta.id,
                    name=meta.name,
                    role=meta.role,
                    capabilities=meta.capabilities,
                    vram_gb=meta.vram_gb,
                    scheduler_model=scheduler_model,
                    ready=True,
                    hot=_is_hot(scheduler_model),
                    source="local",
                )
            )

    # Keep the configured model in the pool when the catalog does not describe
    # it (a pinned node model, or a device whose weights predate the catalog).
    represented = {model.scheduler_model for model in models}
    if configured and configured not in represented:
        suffix = configured.split("/", 1)[1] if "/" in configured else configured
        meta = next(
            (item for item in CATALOG.values() if item.local_model_id == suffix),
            None,
        )
        pinned_node = "--" in suffix
        installed = tags is not None and meta is not None and _tag_present(tags, meta.local_tag)
        if tags is None or pinned_node or installed or meta is None:
            models.append(
                LocalModel(
                    model_id=meta.id if meta else configured,
                    name=meta.name if meta else "本机默认模型",
                    role=meta.role if meta else "standard",
                    capabilities=meta.capabilities if meta else frozenset({"printed"}),
                    vram_gb=meta.vram_gb if meta else 0.0,
                    scheduler_model=configured,
                    ready=True,
                    hot=_is_hot(configured),
                    source="configured",
                )
            )

    # A probe that succeeded and matched nothing still leaves the operator's
    # configured route as the only usable candidate.
    if not models and configured:
        models.append(
            LocalModel(
                model_id=configured,
                name="本机默认模型",
                role="standard",
                capabilities=frozenset({"printed"}),
                vram_gb=0.0,
                scheduler_model=configured,
                ready=True,
                hot=_is_hot(configured),
                source="configured",
            )
        )
    return models


def registration_models(settings: Settings | None = None) -> list[tuple[str, str]]:
    """``(ollama model id, display name)`` to register with V-Scheduler.

    Only applies when the configured OCR upstream *is* the local ollama
    runtime; a node-backed upstream must keep its single declared model.
    """
    settings = settings or get_settings()
    upstream = settings.v_scheduler_ocr_upstream_url.strip()
    ollama = settings.ocr_ollama_api_url.strip()
    if not upstream or not ollama or not _same_runtime(upstream, ollama):
        return []
    tags = ollama_tags(settings)
    if tags is None:
        return []
    rows: list[tuple[str, str]] = []
    for meta in CATALOG.values():
        if meta.enabled and _tag_present(tags, meta.local_tag):
            rows.append((meta.local_model_id, meta.name))
    return rows


def clear_cache() -> None:
    """Test hook: drop memoised probe and hotness state."""
    global _tags_cache
    with _tags_lock:
        _tags_cache = (0.0, None)
    with _hot_lock:
        _hot.clear()


def local_model_meta(settings: Settings | None, model_id: str | None):
    """Return catalog metadata when ``model_id`` is a directly reachable local model.

    Only the local ollama runtime qualifies: a node alias (``--node``) or a
    gateway-backed upstream must keep going through V-Scheduler.
    """
    settings = settings or get_settings()
    if not model_id:
        return None
    suffix = model_id.split("/", 1)[1] if model_id.startswith("manual/") else model_id
    if "--" in suffix or not suffix:
        return None
    if not _same_runtime(
        settings.v_scheduler_ocr_upstream_url, settings.ocr_ollama_api_url
    ):
        return None
    for meta in CATALOG.values():
        if meta.enabled and suffix in (meta.local_model_id, meta.id):
            return meta
    return None


__all__ = [
    "LocalModel",
    "BUNDLED_SCHEDULER_MODEL",
    "REMOTE_SCHEDULER_MODEL",
    "configured_model",
    "local_model_meta",
    "local_models",
    "mark_used",
    "ollama_tags",
    "registration_models",
]
