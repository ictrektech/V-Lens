"""Admin-only OCR node endpoints.

Managed Ollama runtimes, weight preparation and model registration live in
V-Scheduler and ``managed_ocr``; this module only exposes the primary context
check and the ready OCR choices for per-invoice selection.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import config as app_config
from app.auth import current_user, require_admin
from app.config import get_settings
from app.routers import managed_ocr
from app.services import ocr_service

router = APIRouter(prefix="/api/nodes", tags=["Nodes"])


class OcrSelectionRequest(BaseModel):
    deployment_id: str = Field(max_length=128)


@router.get("/me")
async def node_admin_me(user: str = Depends(require_admin)) -> dict:
    return {"username": user, "is_admin": True}


@router.get("/available")
async def available_ocr_nodes(user: str = Depends(current_user)) -> dict:
    """Ready OCR models exposed for per-invoice selection."""
    return {"nodes": managed_ocr.available()}


@router.get("/ocr-options")
async def ocr_node_options(_: str = Depends(require_admin)) -> dict:
    """Managed OCR models selectable as the default OCR node."""
    options = [
        {
            "model_id": row["model_id"],
            "deployment_id": row["model_id"],
            "node_name": row["node_name"],
            "profile": row.get("profile") or "",
        }
        for row in managed_ocr.available()
    ]
    current = (get_settings().v_scheduler_ocr_override_model or "").strip()
    effective = ocr_service.effective_ocr_model(get_settings())
    return {"current": current, "effective": effective, "options": options}


@router.put("/ocr-selection")
async def select_ocr_node(payload: OcrSelectionRequest, _: str = Depends(require_admin)) -> dict:
    """Select a ready managed OCR model, or clear the override to use the primary node."""
    model_id = (payload.deployment_id or "").strip()
    if model_id:
        if model_id not in {row["model_id"] for row in managed_ocr.available()}:
            raise HTTPException(status_code=409, detail="OCR_NODE_NOT_AVAILABLE")
    from app.routers.settings import _update_env_file

    values = {"V_SCHEDULER_OCR_OVERRIDE_MODEL": model_id, "V_LENS_OCR_DEPLOYMENT_ID": ""}
    for key, value in values.items():
        os.environ[key] = value
    _update_env_file(values)
    app_config.clear_settings_cache()
    model = ocr_service.effective_ocr_model(get_settings())
    return {"deployment_id": model_id, "model_id": model}


async def ensure_running_ocr_node(model_id: str) -> dict:
    """Validate a user-selected OCR node; 409 when it is not ready."""
    for managed in managed_ocr.available():
        if managed["model_id"] == model_id:
            return {"model_id": model_id, "node_name": managed["node_name"]}
    raise HTTPException(status_code=409, detail="OCR_NODE_NOT_AVAILABLE")
