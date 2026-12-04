from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
import asyncio

from app.auth import require_admin
from app.config import get_settings
from app.database import get_db
from app.services import ocr_local, ocr_model_provision
from app.services.ocr_catalog import BUNDLED_MODEL, CATALOG

router = APIRouter()


@router.get("/ocr/model-status")
async def ocr_model_status():
    """Whether the vision model is still being provisioned on this device.

    A GPU device downloads ~1.7 GB through the model hub on first start; the UI
    tells the first user why recognition quality is temporarily lower then.
    """
    return ocr_model_provision.snapshot()


@router.get("/ocr/models")
async def supported_ocr_models():
    """Describe the OCR models shipped or provisioned by V-Lens."""
    settings = get_settings()
    repository = ocr_model_provision.model_repository(settings)
    local = {
        model.model_id: model
        for model in await asyncio.to_thread(ocr_local.local_models, settings)
    }

    def card(meta, source: str, repository_value: str | None = None, **extra) -> dict:
        installed = local.get(meta.id)
        return {
            "id": meta.id,
            "name": meta.name,
            "role": meta.role,
            "capabilities": sorted(meta.capabilities),
            "vram_gb": meta.vram_gb,
            "enabled": meta.enabled,
            "ready": bool(installed and installed.ready),
            "scheduler_model": installed.scheduler_model if installed else None,
            "runtime": "ollama" if meta.native else "paddleocr",
            "source": source,
            "repository": repository_value,
            "primary": extra.pop("primary", True),
            "branch": meta.native != "",
            "provisioning": None,
            **extra,
        }

    models = [
        card(BUNDLED_MODEL, source="bundled"),
        card(
            CATALOG["paddleocr-vl-1.6"],
            source="model-hub",
            repository_value=repository or ocr_model_provision.DEFAULT_WORKER_MODEL_REPO,
            provisioning=ocr_model_provision.snapshot() if repository else None,
            primary=bool(repository),
        ),
        *[
            card(meta, source="scheduler-ollama", repository_value=meta.native)
            for meta in CATALOG.values()
            if meta.id != "paddleocr-vl-1.6"
        ],
    ]
    return {"models": models}


@router.post("/ocr/model/prepare")
async def prepare_primary_ocr_model(_: str = Depends(require_admin)):
    """Retry preparing the primary node's configured Model Hub weights."""
    settings = get_settings()
    if not ocr_model_provision.model_repository(settings):
        raise HTTPException(status_code=409, detail="PRIMARY_OCR_MODEL_NOT_CONFIGURED")
    if ocr_model_provision.snapshot()["state"] != "ready":
        ocr_model_provision.schedule_model_provisioning(settings)
    return ocr_model_provision.snapshot()


@router.get("/health")
async def health_check(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "database": "healthy",
            "service": "发票管理系统",
        }
    except Exception as e:
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "database": f"unhealthy: {str(e)}",
                "service": "发票管理系统",
            },
        )
