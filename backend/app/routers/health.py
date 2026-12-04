from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.auth import require_admin
from app.config import get_settings
from app.database import get_db
from app.services import ocr_model_provision
from app.services.ocr_catalog import MODELS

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
    return {
        "models": [
            {
                "id": "pp-ocrv4",
                "name": "PP-OCRv4",
                "runtime": "paddleocr",
                "source": "bundled",
                "repository": None,
                "primary": True,
                "branch": False,
                "provisioning": None,
            },
            {
                "id": ocr_model_provision.model_name(settings),
                "name": "PaddleOCR-VL",
                "runtime": "ollama",
                "source": "model-hub",
                "repository": repository or ocr_model_provision.DEFAULT_WORKER_MODEL_REPO,
                "primary": bool(repository),
                "branch": True,
                "provisioning": ocr_model_provision.snapshot() if repository else None,
            },
            *[
                {
                    "id": model_id, "name": name, "runtime": "ollama",
                    "source": "scheduler-ollama", "repository": native,
                    "primary": True, "branch": True, "provisioning": None,
                }
                for model_id, (name, native, _) in MODELS.items()
            ],
        ],
    }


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
