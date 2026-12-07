"""Read-only view of the fleet-wide Auto routing decision."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import APIRouter, Depends

from app.auth import current_user
from app.config import get_settings
from app.services import ocr_fleet, ocr_local, ocr_router
from app.services.ocr_catalog import BUNDLED_MODEL, CATALOG, ROLE_LABELS

router = APIRouter()


def _model_card(
    meta,
    ready: bool,
    hot: bool,
    scheduler_model: str | None,
    source: str,
    node: str = "",
    cooldown: dict | None = None,
) -> dict:
    return {
        "id": meta.id,
        "name": meta.name,
        "role": meta.role,
        "role_label": ROLE_LABELS.get(meta.role, meta.role),
        "capabilities": sorted(meta.capabilities),
        "vram_gb": meta.vram_gb,
        "load_seconds": meta.load_seconds,
        "page_seconds": meta.page_seconds,
        "version": meta.version,
        "enabled": meta.enabled,
        "ready": ready,
        "hot": hot,
        "scheduler_model": scheduler_model,
        "source": source,
        "node": node,
        "cooldown": cooldown,
    }


def _node_card(model, cooldown: dict | None) -> dict:
    """One worker-node replica; the alias is the instance identity."""
    meta = ocr_fleet.catalog_meta(model.scheduler_model or "")
    return _model_card(
        SimpleNamespace(
            id=model.scheduler_model,
            name=model.name,
            role=model.role,
            capabilities=model.capabilities,
            vram_gb=meta.vram_gb if meta else model.vram_gb,
            load_seconds=meta.load_seconds if meta else 0.0,
            page_seconds=meta.page_seconds if meta else 0.0,
            version=meta.version if meta else "",
            enabled=True,
        ),
        ready=model.ready,
        hot=model.hot,
        scheduler_model=model.scheduler_model,
        source=model.source,
        node=model.node,
        cooldown=cooldown,
    )


def _snapshot() -> dict:
    settings = get_settings()
    local = ocr_local.local_models(settings)
    by_id = {model.model_id: model for model in local}
    fleet = ocr_fleet.instances(settings)
    cooldowns = ocr_fleet.cooldown_snapshot()
    cards = []
    for meta in CATALOG.values():
        installed = by_id.get(meta.id)
        scheduler = installed.scheduler_model if installed else None
        cards.append(
            _model_card(
                meta,
                ready=bool(installed and installed.ready),
                hot=bool(installed and installed.hot),
                scheduler_model=scheduler,
                source=installed.source if installed else "missing",
                cooldown=cooldowns.get(scheduler or ""),
            )
        )
    if not settings.ocr_uses_v_scheduler() and not settings.ocr_service_url.strip():
        bundled = by_id.get(BUNDLED_MODEL.id)
        cards.append(
            _model_card(
                BUNDLED_MODEL,
                ready=bool(bundled and bundled.ready),
                hot=False,
                scheduler_model=BUNDLED_MODEL.id,
                source="bundled" if bundled else "missing",
            )
        )
    if settings.ocr_service_url.strip():
        for model in local:
            if model.model_id not in {card["id"] for card in cards}:
                # Remote service models carry no catalog metadata; the card
                # shape stays identical to catalog cards with neutral defaults.
                cards.append(
                    _model_card(
                        SimpleNamespace(
                            id=model.model_id,
                            name=model.name,
                            role=model.role,
                            capabilities=model.capabilities,
                            vram_gb=model.vram_gb,
                            load_seconds=0.0,
                            page_seconds=0.0,
                            version="",
                            enabled=True,
                        ),
                        ready=model.ready,
                        hot=model.hot,
                        scheduler_model=model.scheduler_model,
                        source=model.source,
                    )
                )
    seen = {card["scheduler_model"] for card in cards if card.get("scheduler_model")}
    for model in fleet:
        if model.source != ocr_fleet.SOURCE_NODE or model.scheduler_model in seen:
            continue
        cards.append(_node_card(model, cooldowns.get(model.scheduler_model or "")))

    task = ocr_router.Task(pages=1, file_type="image")
    payload: dict = {
        "mode": "auto",
        "default_model": ocr_local.configured_model(settings),
        "models": cards,
        "gate": {
            "low_confidence": 60,
            "low_confidence_ratio": 0.4,
            "max_attempts": ocr_router.MAX_ATTEMPTS,
        },
        "plan": None,
        "error": None,
    }
    try:
        plan = ocr_router.plan(task, fleet)
    except ocr_router.RouteError as exc:
        payload["error"] = {"code": exc.code, "message": exc.detail}
        return payload
    payload["plan"] = {
        "model_id": plan.first.model_id,
        "name": plan.first.name,
        "role": plan.role,
        "node": plan.first.node,
        "reason": plan.reason,
        "chain": [
            {
                "model_id": model.model_id,
                "name": model.name,
                "role": model.role,
                "node": model.node,
            }
            for model in plan.chain
        ],
        "missing": list(plan.missing),
    }
    return payload


@router.get("/api/ocr/auto")
async def auto_status(_: str = Depends(current_user)) -> dict:
    """Describe the OCR instances across the fleet and what Auto would pick."""
    return await asyncio.to_thread(_snapshot)
