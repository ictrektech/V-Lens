"""API routes for reimbursement form templates (upload / LLM mapping recognition /
publish lifecycle / blank download) and per-set form preview & export records."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
from datetime import date
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import LOCAL_USER, current_user, is_admin_request, require_admin, tenant_filter
from app.database import get_db
from app.models.reimbursement_template import ReimbursementFormExport, ReimbursementTemplate
from app.schemas.reimbursement_template import (
    FormExportCreatedResponse,
    FormExportRequest,
    FormExportSummaryResponse,
    FormIssue,
    FormPreviewRequest,
    FormPreviewResponse,
    FormRowResponse,
    TemplateCreateResponse,
    TemplateMappingConfirmRequest,
    TemplateMappingSchema,
    TemplateRecognizeResponse,
)
from app.services.audit_service import get_client_info, log_audit, log_audit_no_commit
from app.services.vos_token import access_token_from_headers, reset_vos_token, set_vos_token
from app.services.reimbursement_service import (
    load_set_snapshot,
    sanitize_zip_filename,
)
from app.services.reimbursement_template_service import (
    TemplateValidationError,
    assemble_form_rows,
    build_form_export_file,
    compute_template_sha256,
    recognize_mapping,
    validate_mapping_against_workbook,
    validate_template_bytes,
)
from invoice_core.export.form import FormFillError, build_blank_template_bytes

from app.routers.reimbursement_sets import _content_disposition, _get_owned_set

from pydantic import ValidationError

router = APIRouter()
form_router = APIRouter()

logger = logging.getLogger(__name__)

MAX_FORM_EXPORT_BYTES = 20 * 1024 * 1024


async def _get_template(db: AsyncSession, template_id: int) -> ReimbursementTemplate:
    tmpl = (
        await db.execute(select(ReimbursementTemplate).where(ReimbursementTemplate.id == template_id))
    ).scalar_one_or_none()
    if not tmpl:
        raise HTTPException(status_code=404, detail="模板不存在")
    return tmpl


async def _get_owned_template(
    db: AsyncSession, template_id: int, user: str, admin: bool = False
) -> ReimbursementTemplate:
    """Management access: the uploading tenant, or any admin (when ``admin``).

    A draft is a personal template usable by its owner; admins additionally
    manage company-wide publishing.
    """
    stmt = select(ReimbursementTemplate).where(ReimbursementTemplate.id == template_id)
    if not admin:
        stmt = stmt.where(tenant_filter(ReimbursementTemplate, user))
    tmpl = (await db.execute(stmt)).scalar_one_or_none()
    if not tmpl:
        raise HTTPException(status_code=404, detail="模板不存在")
    return tmpl


def _mapping_schema(tmpl: ReimbursementTemplate) -> TemplateMappingSchema:
    if not tmpl.mapping_json:
        raise HTTPException(status_code=400, detail="模板映射尚未配置，无法使用")
    try:
        return TemplateMappingSchema.model_validate(tmpl.mapping_json)
    except ValidationError as exc:
        raise HTTPException(status_code=500, detail="模板映射数据损坏，请联系管理员") from exc


def _template_to_response(tmpl: ReimbursementTemplate) -> TemplateCreateResponse:
    return TemplateCreateResponse(
        id=tmpl.id,
        name=tmpl.name,
        version=tmpl.version,
        status=tmpl.status,
        is_default=bool(tmpl.is_default),
        subjects=list(tmpl.subjects_json or []),
        mapping=tmpl.mapping_json,
    )


async def _store_template(
    db: AsyncSession,
    user: str,
    *,
    name: str,
    version: Optional[str],
    data: bytes,
    filename: str,
    mapping: Optional[dict],
) -> ReimbursementTemplate:
    validate_template_bytes(data, filename)
    warnings: List[str] = []
    if mapping:
        try:
            schema = TemplateMappingSchema.model_validate(mapping)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"映射 JSON 不合法：{exc.errors()[:3]}") from exc
        try:
            warnings = validate_mapping_against_workbook(schema, data)
        except TemplateValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        sheet_name = schema.sheet
        subjects = schema.subjects
    else:
        sheet_name = ""
        subjects = []

    tmpl = ReimbursementTemplate(
        name=name,
        version=version,
        sheet_name=sheet_name,
        file_data=data,
        file_sha256=compute_template_sha256(data),
        file_size=len(data),
        mapping_json=mapping,
        subjects_json=subjects,
        status="draft",
        user_id=user,
    )
    db.add(tmpl)
    await db.flush()
    if warnings:
        logger.warning("模板 %s 上传警告：%s", name, "; ".join(warnings))
    return tmpl


@router.get("")
async def list_templates(
    include_drafts: int = 0,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(ReimbursementTemplate)
    if include_drafts:
        # Published templates are a shared company asset; drafts are tenant-private.
        stmt = stmt.where(
            or_(
                ReimbursementTemplate.status == "published",
                tenant_filter(ReimbursementTemplate, user),
            )
        )
    else:
        stmt = stmt.where(ReimbursementTemplate.status == "published")
    stmt = stmt.order_by(ReimbursementTemplate.is_default.desc(), ReimbursementTemplate.id.desc())
    templates = (await db.execute(stmt)).scalars().all()
    return [_template_to_response(t).model_dump() for t in templates]


@router.post("")
async def upload_template(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(...),
    version: Optional[str] = Form(None),
    mapping_json: Optional[str] = Form(None),
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    data = await file.read()
    mapping: Optional[dict] = None
    if mapping_json:
        try:
            mapping = json.loads(mapping_json)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="mapping_json 不是合法 JSON") from exc
    try:
        tmpl = await _store_template(db, user, name=name, version=version, data=data,
                                     filename=file.filename or "", mapping=mapping)
    except TemplateValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_template", entity_id=tmpl.id, action="create",
        new_value={"name": name, "sha256": tmpl.file_sha256},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return _template_to_response(tmpl)


@router.post("/recognize")
async def recognize_template_mapping(
    request: Request,
    file: UploadFile = File(...),
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.llm_service import get_llm_service

    data = await file.read()
    # v_scheduler provider 的凭据是调用者的 VOS token（per-request ContextVar），
    # 不注入就会以 "missing api_key" 失败
    vos_handle = set_vos_token(access_token_from_headers(request.headers))
    try:
        validate_template_bytes(data, file.filename or "")
        draft = await recognize_mapping(data, file.filename or "", get_llm_service())
    except TemplateValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        reset_vos_token(vos_handle)
    warnings = draft.pop("_warnings", [])
    return TemplateRecognizeResponse(
        mapping=draft, sheet=str(draft.get("sheet", "")), warnings=warnings
    )


@router.post("/{template_id}/mapping")
async def confirm_template_mapping(
    template_id: int,
    payload: TemplateMappingConfirmRequest,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    admin = await is_admin_request(request)
    tmpl = await _get_owned_template(db, template_id, user, admin=admin)
    try:
        schema = TemplateMappingSchema.model_validate(payload.mapping)
        warnings = validate_mapping_against_workbook(schema, tmpl.file_data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"映射 JSON 不合法：{exc.errors()[:3]}") from exc
    except TemplateValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    tmpl.mapping_json = schema.model_dump()
    tmpl.subjects_json = schema.subjects
    tmpl.sheet_name = schema.sheet
    if payload.publish:
        if admin:
            tmpl.status = "published"
        else:
            # Non-admins confirm the mapping but keep the template personal.
            tmpl.status = "draft"
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_template", entity_id=tmpl.id,
        action="publish" if payload.publish else "mapping_confirm",
        new_value={"subjects": schema.subjects, "status": tmpl.status},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return _template_to_response(tmpl)


@router.post("/{template_id}/publish")
async def publish_template(
    template_id: int,
    request: Request,
    user: str = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    tmpl = await _get_owned_template(db, template_id, user, admin=True)
    if not tmpl.mapping_json:
        raise HTTPException(status_code=400, detail="模板映射尚未确认，不能发布")
    tmpl.status = "published"
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_template", entity_id=tmpl.id, action="publish",
        new_value={"status": "published"},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return _template_to_response(tmpl)


@router.post("/{template_id}/disable")
async def disable_template(
    template_id: int,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    admin = await is_admin_request(request)
    tmpl = await _get_owned_template(db, template_id, user, admin=admin)
    tmpl.status = "disabled"
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_template", entity_id=tmpl.id, action="disable",
        new_value={"status": "disabled"},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return _template_to_response(tmpl)


@router.get("/{template_id}/file")
async def download_blank_template(
    template_id: int,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(ReimbursementTemplate).where(ReimbursementTemplate.id == template_id)
    tmpl = (await db.execute(stmt)).scalar_one_or_none()
    if not tmpl:
        raise HTTPException(status_code=404, detail="模板不存在")
    if tmpl.status == "disabled":
        raise HTTPException(status_code=404, detail="模板已停用")
    if tmpl.status == "draft" and tmpl.user_id not in (user, None):
        # Draft templates are tenant-private until published.
        raise HTTPException(status_code=404, detail="模板不存在")
    mapping = _mapping_schema(tmpl)
    try:
        blank = await asyncio.to_thread(build_blank_template_bytes, tmpl.file_data, mapping.model_dump())
    except FormFillError as exc:
        raise HTTPException(status_code=422, detail=f"无法生成空白模板：{exc}") from exc
    filename = sanitize_zip_filename(f"{tmpl.name}_空白模板.xlsx", ".xlsx")
    client_info = get_client_info(request)
    await log_audit(
        db=db, entity_type="reimbursement_template", entity_id=tmpl.id,
        action="download_blank", user_id=user,
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    return StreamingResponse(
        io.BytesIO(blank),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(f"template_{tmpl.id}.xlsx", filename)},
    )


# ---------------------------------------------------------------------------
# Per-set form endpoints (preview / export / records)
# ---------------------------------------------------------------------------


async def _build_preview(
    db: AsyncSession,
    set_id: int,
    user: str,
    payload: FormPreviewRequest,
) -> tuple[ReimbursementTemplate, TemplateMappingSchema, list, list, dict]:
    await _get_owned_set(db, set_id, user)
    tmpl = await _get_template(db, payload.template_id)
    # Company-wide published templates are usable by everyone; a draft is a
    # personal template usable by its owner (same ownership rule as
    # tenant_filter, including standalone local rows).
    published = tmpl.status == "published"
    own_draft = tmpl.status == "draft" and (
        tmpl.user_id == user or (user == LOCAL_USER and tmpl.user_id is None)
    )
    if not (published or own_draft):
        raise HTTPException(status_code=400, detail="模板未发布或已停用")
    mapping = _mapping_schema(tmpl)
    snapshot = await load_set_snapshot(db, set_id, include_blobs=False)
    rows, issues, totals = assemble_form_rows(
        snapshot.records, mapping, payload.header,
        {r.invoice_id: r for r in payload.rows},
        check_issues=snapshot.issues,
    )
    return tmpl, mapping, rows, issues, totals


@form_router.get("/api/reimbursement-sets/{set_id}/form-options")
async def form_options(
    set_id: int,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_set(db, set_id, user)
    stmt = (
        select(ReimbursementTemplate)
        .where(
            or_(
                ReimbursementTemplate.status == "published",
                # Personal drafts: usable by their owner only.
                (ReimbursementTemplate.status == "draft")
                & tenant_filter(ReimbursementTemplate, user),
            )
        )
        .order_by(ReimbursementTemplate.is_default.desc(), ReimbursementTemplate.id.desc())
    )
    templates = (await db.execute(stmt)).scalars().all()
    return {
        "templates": [
            {"id": t.id, "name": t.name, "version": t.version, "is_default": t.is_default,
             "subjects": list(t.subjects_json or [])}
            for t in templates
        ],
        "header_defaults": {"fill_date": date.today().isoformat(), "applicant": user},
    }


@form_router.post("/api/reimbursement-sets/{set_id}/form-preview")
async def form_preview(
    set_id: int,
    payload: FormPreviewRequest,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    tmpl, _mapping, rows, issues, totals = await _build_preview(db, set_id, user, payload)
    return FormPreviewResponse(
        template_id=tmpl.id,
        template_name=tmpl.name,
        rows=[FormRowResponse(**row) for row in rows],
        issues=issues,
        totals=totals,
    )


def _require_exportable(issues: List[FormIssue], allow_warnings: bool) -> None:
    errors = [i for i in issues if i.level == "error"]
    if errors:
        raise HTTPException(status_code=409, detail={
            "code": "FORM_VALIDATION_ERRORS",
            "message": "存在阻断问题，无法导出报销单",
            "issues": [i.model_dump() for i in issues],
        })
    warnings = [i for i in issues if i.level == "warning"]
    if warnings and not allow_warnings:
        raise HTTPException(status_code=409, detail={
            "code": "FORM_WARNINGS_UNCONFIRMED",
            "message": "存在警告，请确认后重试（allow_warnings=true）",
            "issues": [i.model_dump() for i in issues],
        })


@form_router.post("/api/reimbursement-sets/{set_id}/form-export")
async def form_export(
    set_id: int,
    payload: FormExportRequest,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    tmpl, mapping, rows, issues, _totals = await _build_preview(db, set_id, user, payload)
    _require_exportable(issues, payload.allow_warnings)
    if not rows:
        raise HTTPException(status_code=400, detail="报销集为空，无法生成报销单")

    header = payload.header.model_dump()
    if not header.get("fill_date"):
        header["fill_date"] = date.today().isoformat()
    try:
        file_bytes = await asyncio.to_thread(
            build_form_export_file, tmpl.file_data, mapping.model_dump(), header, rows
        )
    except FormFillError as exc:
        raise HTTPException(status_code=422, detail=f"模板填充失败：{exc}") from exc
    if len(file_bytes) > MAX_FORM_EXPORT_BYTES:
        raise HTTPException(status_code=413, detail="生成的报销单文件过大")

    applicant = payload.header.applicant or user
    category = payload.header.category or "费用"
    raw_name = f"{applicant}_{category}_{date.today().strftime('%Y%m%d')}_费用报销单.xlsx"
    filename = sanitize_zip_filename(raw_name, ".xlsx")
    record = ReimbursementFormExport(
        set_id=set_id,
        template_id=tmpl.id,
        header_json=header,
        rows_json=rows,
        issues_json=[i.model_dump() for i in issues],
        file_data=file_bytes,
        file_sha256=hashlib.sha256(file_bytes).hexdigest(),
        file_size=len(file_bytes),
        row_count=len(rows),
        user_id=user,
    )
    db.add(record)
    await db.flush()
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_form_export", entity_id=record.id, action="create",
        new_value={"set_id": set_id, "template_id": tmpl.id, "row_count": len(rows)},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return FormExportCreatedResponse(export_id=record.id, file_name=filename, row_count=len(rows))


@form_router.get("/api/reimbursement-sets/{set_id}/form-exports")
async def list_form_exports(
    set_id: int,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_set(db, set_id, user)
    stmt = (
        select(ReimbursementFormExport)
        .where(
            ReimbursementFormExport.set_id == set_id,
            ReimbursementFormExport.status == "generated",
            tenant_filter(ReimbursementFormExport, user),
        )
        .order_by(ReimbursementFormExport.id.desc())
    )
    records = (await db.execute(stmt)).scalars().all()
    out = []
    for rec in records:
        out.append(FormExportSummaryResponse(
            id=rec.id,
            template_id=rec.template_id,
            template_name=rec.template.name if rec.template else "",
            file_name=f"form_export_{rec.id}.xlsx",
            file_size=rec.file_size,
            row_count=rec.row_count,
            created_at=rec.created_at.isoformat(),
        ).model_dump())
    return out


@form_router.get("/api/reimbursement-sets/{set_id}/form-exports/{export_id}/file")
async def download_form_export(
    set_id: int,
    export_id: int,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_set(db, set_id, user)
    rec = (
        await db.execute(
            select(ReimbursementFormExport).where(
                ReimbursementFormExport.id == export_id,
                ReimbursementFormExport.set_id == set_id,
                tenant_filter(ReimbursementFormExport, user),
            )
        )
    ).scalar_one_or_none()
    if not rec or rec.status != "generated":
        raise HTTPException(status_code=404, detail="导出记录不存在")
    header = rec.header_json or {}
    raw_name = f"{header.get('applicant') or user}_{header.get('category') or '费用'}_" \
               f"{rec.created_at.strftime('%Y%m%d')}_费用报销单.xlsx"
    filename = sanitize_zip_filename(raw_name, ".xlsx")
    client_info = get_client_info(request)
    await log_audit(
        db=db, entity_type="reimbursement_form_export", entity_id=rec.id,
        action="download", user_id=user,
        new_value={"set_id": set_id},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    return StreamingResponse(
        io.BytesIO(rec.file_data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(f"form_export_{rec.id}.xlsx", filename)},
    )


@form_router.delete("/api/reimbursement-sets/{set_id}/form-exports/{export_id}")
async def delete_form_export(
    set_id: int,
    export_id: int,
    request: Request,
    user: str = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_set(db, set_id, user)
    rec = (
        await db.execute(
            select(ReimbursementFormExport).where(
                ReimbursementFormExport.id == export_id,
                ReimbursementFormExport.set_id == set_id,
                tenant_filter(ReimbursementFormExport, user),
            )
        )
    ).scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="导出记录不存在")
    rec.status = "deleted"
    rec.file_data = b""
    client_info = get_client_info(request)
    await log_audit_no_commit(
        db=db, entity_type="reimbursement_form_export", entity_id=rec.id, action="delete",
        old_value={"set_id": set_id, "row_count": rec.row_count},
        ip_address=client_info.get("ip_address"), user_agent=client_info.get("user_agent"),
    )
    await db.commit()
    return {"deleted": export_id}
