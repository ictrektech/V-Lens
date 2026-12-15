import asyncio
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi.errors import RateLimitExceeded

from app.config import get_settings
from app.routers import (
    documents,
    health,
    invoices,
    managed_ocr,
    mcp,
    nodes,
    ocr_auto,
    ocr_endpoint,
    reimbursement_sets,
    reimbursement_templates,
    settings as settings_router,
)
from app.rate_limit import limiter

settings = get_settings()

app = FastAPI(
    title="发票管理系统",
    description="Invoice Manager API - 发票上传、解析、管理系统",
    version="1.0.0",
    docs_url=None if settings.vos_mode else "/docs",
)

if settings.vos_mode:
    @app.get("/docs", include_in_schema=False)
    async def vos_api_documentation():
        return get_swagger_ui_html(
            openapi_url="/app/com.ictrek.v-lens/openapi.json",
            title="V-Lens API",
        )

# Add rate limiter to app state
app.state.limiter = limiter

# Custom rate limit exceeded handler with Chinese message
@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": f"请求过于频繁，请稍后再试。限制: {exc.detail}"}
    )

# CORS configuration. VOS serves the app from the same origin through the
# gateway, so the standalone localhost allowances only apply outside VOS mode.
if not settings.vos_mode:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://localhost:15173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include routers
app.include_router(health.router, prefix="/api", tags=["Health"])
app.include_router(invoices.router, prefix="/api/invoices", tags=["Invoices"])
app.include_router(
    reimbursement_sets.router,
    prefix="/api/reimbursement-sets",
    tags=["Reimbursement Sets"],
)
app.include_router(settings_router.router, prefix="/api/settings", tags=["Settings"])
app.include_router(
    reimbursement_templates.router,
    prefix="/api/reimbursement-templates",
    tags=["Reimbursement Templates"],
)
app.include_router(reimbursement_templates.form_router, tags=["Reimbursement Templates"])
app.include_router(documents.router, prefix="/api/documents", tags=["Documents"])
app.include_router(nodes.router, tags=["Nodes"])
app.include_router(nodes.weights_router, tags=["Node weights"])
app.include_router(managed_ocr.router, tags=["Managed OCR"])
app.include_router(ocr_auto.router, tags=["OCR Auto"])
app.include_router(mcp.router, prefix="/mcp", tags=["MCP"])
# PaddleX-serving-compatible V-Lens Auto endpoint at the root: V-Scheduler
# forwards /v1/ocr calls for v-lens-auto to {registered base_url}/ocr-auto/ocr.
app.include_router(ocr_endpoint.router, tags=["OCR"])


@app.on_event("startup")
async def startup():
    from app.database import init_db
    await init_db()
    # GPU profile: make sure the ollama runtime serving OCR actually has the
    # weights (downloads through the model hub on first start, no manual step).
    from app.services.ocr_model_provision import schedule_model_provisioning
    schedule_model_provisioning(get_settings())
    # Register the configured OCR upstream with the V-Scheduler gateway using
    # the platform-injected admin token: deploy and the model is catalog-visible.
    from app.services.ocr_service import schedule_background_registration
    schedule_background_registration(get_settings())
    if settings.vos_mode:
        app.state.ocr_auto_registration_task = asyncio.create_task(ocr_endpoint.reconcile_auto_registration())
        app.state.ocr_catalog_task = asyncio.create_task(nodes.reconcile_worker_catalog())
        app.state.managed_ocr_task = asyncio.create_task(managed_ocr.reconcile())
        from app.services import ocr_fleet
        app.state.ocr_fleet_task = asyncio.create_task(ocr_fleet.reconcile())


@app.on_event("shutdown")
async def shutdown():
    for name in ("ocr_auto_registration_task", "ocr_catalog_task", "managed_ocr_task", "ocr_fleet_task"):
        task = getattr(app.state, name, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def mount_spa(target_app: FastAPI, static_dir: Path) -> None:
    """Mount built SPA static assets and catch-all fallback on target_app."""
    resolved_static_dir = static_dir.resolve()
    assets_dir = resolved_static_dir / "assets"
    if assets_dir.is_dir():
        target_app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @target_app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            try:
                candidate = (resolved_static_dir / full_path).resolve()
                is_safe_file = (
                    resolved_static_dir in candidate.parents
                    and candidate.is_file()
                )
            except (ValueError, OSError):
                raise HTTPException(status_code=404, detail="Not Found")
            if is_safe_file:
                return FileResponse(candidate)
        return FileResponse(resolved_static_dir / "index.html")


STATIC_DIR = (Path(__file__).resolve().parent.parent / "static").resolve()

if STATIC_DIR.is_dir():
    mount_spa(app, STATIC_DIR)
else:
    @app.get("/")
    async def root():
        return {"message": "发票管理系统 API", "version": "1.0.0"}
