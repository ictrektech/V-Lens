from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.database import get_db

router = APIRouter()


@router.get("/ocr/model-status")
async def ocr_model_status():
    """Whether the vision model is still being provisioned on this device.

    A GPU device downloads ~1.7 GB through the model hub on first start; the UI
    tells the first user why recognition quality is temporarily lower then.
    """
    from app.services.ocr_model_provision import snapshot

    return snapshot()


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
