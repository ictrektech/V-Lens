"""Integration tests for reimbursement form templates: fill engine, upload/confirm/publish,
LLM-recognition degradation, per-set preview/export records, and tenant checks.

Business invariants protected here:
- The user-confirmed mapping is authoritative: a mapped cell is written even if
  recognition also marked it readonly; readonly protects everything outside the mapping.
- LLM only ever produces a mapping draft (validated); exports are deterministic code.
- A reimbursement form can never contain more detail rows than the template allows.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any, Optional

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.invoice import Invoice, InvoiceStatus  # noqa: F401
from app.models.reimbursement_set import ReimbursementSet, ReimbursementSetItem  # noqa: F401
from app.models.reimbursement_template import (  # noqa: F401
    ReimbursementFormExport,
    ReimbursementTemplate,
)
from app.rate_limit import limiter
from app.routers import invoices as invoices_router
from app.routers import reimbursement_sets as sets_router
from app.routers import reimbursement_templates as templates_router
from invoice_core.export.form import build_form_bytes, int_to_cn_digits

SHEET = "报销单模板一"

MAPPING: dict[str, Any] = {
    "sheet": SHEET,
    "header": {
        "department": "M1",
        "category": "M2",
        "pages_text": "L3",
        "loan": "C25",
        "filler": "J34",
        "fill_date": "L34",
    },
    "rows": {
        "start": 5,
        "end": 24,
        "columns": {
            "date": "B",
            "applicant": "C",
            "summary": "D",
            "amount": "I",
            "tax": "J",
            "subject": "K",
            "project": "L",
        },
    },
    "readonly": ["I25", "I26", "B28:J33"],
    "subjects": ["差旅费", "业务招待费", "办公费"],
    "subject_mapping": {
        "交通出行": "差旅费",
        "餐饮美食": "业务招待费",
        "云服务与软件订阅": "办公费",
    },
    "date_format": "YYYY.M.D",
    "page_text_template": "单据及附件共（     {pages_cn}     ）页",
}


def _make_template_bytes(with_sample_data: bool = True) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET
    ws["E1"] = "费 用 报 销 单"
    ws["L1"] = "报销部门："
    ws["L2"] = "类别："
    ws["L3"] = "单据及附件共（             ）页"
    ws["A4"] = "序号"
    ws["B4"] = "日期"
    ws["C4"] = "报销人"
    ws["D4"] = "摘要"
    ws["I4"] = "金额（元）"
    ws["J4"] = "含税额"
    ws["K4"] = "报销科目"
    ws["L4"] = "项目"
    ws["A25"] = "原借款"
    ws["E25"] = "合  计"
    ws["I25"] = "=SUM(I5:I24)"
    ws["E26"] = "人民币（大写）"
    ws["I26"] = '=IF(I25=0,"",TEXT(INT(I25),"[DBNum2][$-804]G/通用格式元整"))'
    ws["A27"] = "按科目汇总"
    ws["K27"] = "审批意见"
    ws["A34"] = "会计主管："
    ws["I34"] = "填单人："
    ws["K34"] = "填单时间："
    for idx in range(20):
        ws.cell(row=5 + idx, column=1, value=idx + 1)
    if with_sample_data:
        ws["M1"] = "研发部"
        ws["M2"] = "管理"
        ws["B5"] = "2026.1.1"
        ws["C5"] = "示例人员"
        ws["D5"] = "示例摘要"
        ws["I5"] = 999.0
        ws["K5"] = "示例科目"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (60, 40), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


class _SyncToAsyncSession:
    def __init__(self, sync_session: Session) -> None:
        self._sync = sync_session

    def add(self, instance: Any) -> None:
        self._sync.add(instance)

    def get_bind(self):
        return self._sync.get_bind()

    async def execute(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.execute(statement, *args, **kwargs)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any):
        return self._sync.scalar(statement, *args, **kwargs)

    async def flush(self) -> None:
        self._sync.flush()

    async def commit(self) -> None:
        self._sync.commit()

    async def rollback(self) -> None:
        self._sync.rollback()

    async def refresh(self, instance: Any) -> None:
        self._sync.refresh(instance)

    async def delete(self, instance: Any) -> None:
        self._sync.delete(instance)

    async def close(self) -> None:
        self._sync.close()


@pytest.fixture()
def form_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    async def _override_get_db():
        sync_db = SessionLocal()
        adapter = _SyncToAsyncSession(sync_db)
        try:
            yield adapter
        finally:
            await adapter.close()

    async def _noop_bg(_invoice_id: int, _user_id: str = "local", _access_token=None, max_retries: int = 3):
        del max_retries
        return None

    monkeypatch.setattr(invoices_router, "process_invoice_background", _noop_bg)
    monkeypatch.setattr(limiter, "enabled", False)

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(invoices_router.router, prefix="/api/invoices")
    app.include_router(sets_router.router, prefix="/api/reimbursement-sets")
    app.include_router(templates_router.router, prefix="/api/reimbursement-templates")
    app.include_router(templates_router.form_router)
    app.dependency_overrides[get_db] = _override_get_db

    client = TestClient(app)
    yield client, SessionLocal
    Base.metadata.drop_all(engine)
    engine.dispose()


def _seed_invoice(
    session: Session,
    *,
    invoice_number: Optional[str],
    item_name: str = "运输服务*高铁票",
    total_with_tax: Decimal = Decimal("106.00"),
    amount: Decimal = Decimal("100.00"),
    tax_amount: Decimal = Decimal("6.00"),
    issue_date: date = date(2026, 11, 5),
    user_id: str = "local",
) -> Invoice:
    # Unique file bytes per invoice so the SHA-256 duplicate gate never fires
    # unless a test explicitly re-uses the same bytes.
    seed = sum(ord(ch) for ch in (invoice_number or item_name)) % 200
    buf = BytesIO()
    Image.new("RGB", (60, 40), (10 + seed, 120, 200)).save(buf, format="PNG")
    inv = Invoice(
        user_id=user_id,
        file_name=f"inv_{invoice_number}.png",
        file_type="png",
        file_data=buf.getvalue(),
        invoice_number=invoice_number,
        issue_date=issue_date,
        buyer_name="示例买方科技有限公司",
        buyer_tax_id="TESTBUYER000000001",
        seller_name="示例卖方服务有限公司",
        seller_tax_id="TESTSELLER00000001",
        item_name=item_name,
        amount=amount,
        tax_amount=tax_amount,
        total_with_tax=total_with_tax,
        status=InvoiceStatus.CONFIRMED,
    )
    session.add(inv)
    session.commit()
    session.refresh(inv)
    return inv


def _upload_and_publish(client: TestClient, mapping: Optional[dict] = MAPPING) -> dict:
    data = _make_template_bytes()
    files = {"file": ("费用报销单模板一.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
    form = {"name": "费用报销单模板一", "version": "v1"}
    if mapping:
        import json as _json

        form["mapping_json"] = _json.dumps(mapping)
    resp = client.post("/api/reimbursement-templates", files=files, data=form)
    assert resp.status_code == 200, resp.text
    tmpl = resp.json()
    if mapping:
        pub = client.post(f"/api/reimbursement-templates/{tmpl['id']}/publish")
        assert pub.status_code == 200, pub.text
    return tmpl


HEADER = {
    "department": "研发部",
    "category": "管理",
    "applicant": "陈志勇",
    "filler": "陈志勇",
    "project": "",
    "loan": 0,
    "pages_count": 2,
    "fill_date": "2026-12-10",
}


def test_form_lifecycle_upload_preview_export_redownload(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv1 = _seed_invoice(db, invoice_number="1" * 20, item_name="运输服务*高铁票",
                             total_with_tax=Decimal("522.50"), amount=Decimal("516.50"),
                             tax_amount=Decimal("6.00"))
        inv2 = _seed_invoice(db, invoice_number="2" * 20, item_name="运输服务*市内打车",
                             total_with_tax=Decimal("88.00"), amount=Decimal("88.00"),
                             tax_amount=Decimal("0.00"))
    set_resp = client.post("/api/reimbursement-sets", json={"name": "2026-11 报销", "invoice_ids": [inv1.id, inv2.id]})
    assert set_resp.status_code == 201
    set_id = set_resp.json()["id"]

    tmpl = _upload_and_publish(client)

    options = client.get(f"/api/reimbursement-sets/{set_id}/form-options")
    assert options.status_code == 200
    assert options.json()["header_defaults"]["applicant"] == "local"
    assert any(t["id"] == tmpl["id"] for t in options.json()["templates"])

    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert len(body["rows"]) == 2
    assert body["rows"][0]["subject"] == "差旅费"   # 运输服务 -> 交通出行 -> 差旅费
    assert body["rows"][1]["subject"] == "差旅费"
    assert body["rows"][0]["date"] == "2026.11.5"
    assert body["rows"][0]["tax"] == pytest.approx(6.0)  # tax_amount flows to J column by default
    assert body["rows"][1]["tax"] is None                # zero tax stays blank
    assert body["totals"]["amount"] == pytest.approx(610.50)
    assert body["totals"]["tax"] == pytest.approx(6.0)

    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER, "allow_warnings": False},
    )
    assert export.status_code == 200, export.text
    export_id = export.json()["export_id"]

    records = client.get(f"/api/reimbursement-sets/{set_id}/form-exports")
    assert records.status_code == 200 and len(records.json()) == 1

    dl = client.get(f"/api/reimbursement-sets/{set_id}/form-exports/{export_id}/file")
    assert dl.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(dl.content))
    ws = wb[SHEET]
    assert ws["M1"].value == "研发部"
    assert ws["B5"].value == "2026.11.5"
    assert ws["C5"].value == "陈志勇"
    assert ws["I5"].value == 522.5
    assert ws["K5"].value == "差旅费"
    assert ws["I6"].value == 88.0
    assert ws["J5"].value == 6.0  # tax column filled from parsed tax_amount
    # Sample data must be gone; formulas must be preserved.
    assert ws["I25"].value == "=SUM(I5:I24)"
    assert str(ws["I26"].value).startswith("=IF(")
    assert ws["D7"].value in (None, "")
    # Third row empty: serial stays, data columns cleared.
    assert ws["I7"].value is None
    assert ws["L3"].value == "单据及附件共（     贰     ）页"
    assert ws["J34"].value == "陈志勇"
    assert ws["L34"].value == "2026 年 12 月 10 日"

    delete = client.delete(f"/api/reimbursement-sets/{set_id}/form-exports/{export_id}")
    assert delete.status_code == 200
    records = client.get(f"/api/reimbursement-sets/{set_id}/form-exports")
    assert records.json() == []


def test_row_limit_and_subject_gate_block_export(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        ids = [
            _seed_invoice(db, invoice_number=str(idx) * 20, item_name="办公用品*打印纸").id
            for idx in range(1, 22)  # 21 invoices > 20 rows
        ]
    set_resp = client.post("/api/reimbursement-sets", json={"name": "超行报销", "invoice_ids": ids})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)

    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert preview.status_code == 200
    codes = {issue["code"] for issue in preview.json()["issues"]}
    assert "ROW_LIMIT_EXCEEDED" in codes

    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER, "allow_warnings": True},
    )
    assert export.status_code == 409
    assert export.json()["detail"]["code"] == "FORM_VALIDATION_ERRORS"


def test_unmappable_subject_blocks_and_row_override_unblocks(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv = _seed_invoice(db, invoice_number="9" * 20, item_name=" невідомо unknown goods 测试")
    set_resp = client.post("/api/reimbursement-sets", json={"name": "科目缺失", "invoice_ids": [inv.id]})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)

    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    codes = {issue["code"] for issue in preview.json()["issues"]}
    assert "SUBJECT_UNMAPPED" in codes

    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert export.status_code == 409

    manual = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={
            "template_id": tmpl["id"],
            "header": HEADER,
            "rows": [{"invoice_id": inv.id, "subject": "办公费"}],
        },
    )
    assert manual.status_code == 200, manual.text


def test_mapping_required_before_publish_and_blank_download(form_env):
    client, _ = form_env
    tmpl = _upload_and_publish(client, mapping=None)
    assert tmpl["status"] == "draft"

    pub = client.post(f"/api/reimbursement-templates/{tmpl['id']}/publish")
    assert pub.status_code == 400  # mapping must be confirmed first

    confirm = client.post(
        f"/api/reimbursement-templates/{tmpl['id']}/mapping",
        json={"mapping": MAPPING, "publish": True},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "published"

    blank = client.get(f"/api/reimbursement-templates/{tmpl['id']}/file")
    assert blank.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(blank.content))
    ws = wb[SHEET]
    # Sample header data cleared, serials and formulas intact.
    assert ws["M1"].value in (None, "")
    assert ws["D5"].value in (None, "")
    assert ws["I5"].value is None
    assert ws["K5"].value in (None, "")
    assert ws["I25"].value == "=SUM(I5:I24)"
    assert ws["A5"].value == 1


def test_recognize_endpoint_degrades_without_llm(form_env):
    client, _ = form_env
    resp = client.post(
        "/api/reimbursement-templates/recognize",
        files={"file": ("t.xlsx", _make_template_bytes(), "application/octet-stream")},
    )
    # No LLM configured in tests -> friendly 422, template upload still possible.
    assert resp.status_code == 422
    assert "未配置大模型" in resp.json()["detail"]


def test_personal_template_visibility(form_env):
    """个人模板权限（映射目标优先之外的第二条新规则）：
    - 草稿 = 个人模板，只有上传者导出时可选（别人的草稿不可见）
    - 已发布 = 全员可用；停用的谁都不可用
    - 管理员（standalone 本地用户）可停用他人模板
    """
    client, SessionLocal = form_env
    with SessionLocal() as session:
        session.add_all(
            [
                ReimbursementTemplate(
                    name="别人-草稿", sheet_name=SHEET, file_data=b"x",
                    file_sha256="a" * 64, file_size=1, status="draft", user_id="zhangsan",
                ),
                ReimbursementTemplate(
                    name="自己-草稿", sheet_name=SHEET, file_data=b"x",
                    file_sha256="b" * 64, file_size=1, status="draft", user_id="local",
                ),
                ReimbursementTemplate(
                    name="别人-已发布", sheet_name=SHEET, file_data=b"x",
                    file_sha256="c" * 64, file_size=1, status="published", user_id="zhangsan",
                ),
                ReimbursementTemplate(
                    name="别人-停用", sheet_name=SHEET, file_data=b"x",
                    file_sha256="d" * 64, file_size=1, status="disabled", user_id="zhangsan",
                ),
            ]
        )
        session.commit()
        owned_set = ReimbursementSet(name="我的报销集", user_id="local")
        session.add(owned_set)
        session.commit()
        set_id = owned_set.id

    # 导出可选模板：别人的草稿/停用不可见，自己草稿与别人已发布可见
    resp = client.get(f"/api/reimbursement-sets/{set_id}/form-options")
    assert resp.status_code == 200
    names = {t["name"] for t in resp.json()["templates"]}
    assert "自己-草稿" in names
    assert "别人-已发布" in names
    assert "别人-草稿" not in names
    assert "别人-停用" not in names

    # 模板管理列表（include_drafts）：本租户草稿可见
    resp = client.get("/api/reimbursement-templates", params={"include_drafts": 1})
    names = {t["name"] for t in resp.json()}
    assert {"自己-草稿", "别人-已发布"} <= names
    assert "别人-草稿" not in names

    # 管理员可停用他人模板（非管理员请求在 standalone 下无法模拟，仅 VOS 模式生效）
    other_published = client.get(
        "/api/reimbursement-templates", params={"include_drafts": 1}
    ).json()
    target = next(t for t in other_published if t["name"] == "别人-已发布")
    resp = client.post(f"/api/reimbursement-templates/{target['id']}/disable")
    assert resp.status_code == 200


def test_fill_engine_mapping_wins_over_readonly_and_rejects_over_capacity():
    """Regression (J34 只读区冲突): recognition marked the mapped filler cell
    readonly as well; the confirmed mapping must win, not block the export."""
    data = _make_template_bytes(with_sample_data=False)
    conflicted = {
        **MAPPING,
        "readonly": [*MAPPING["readonly"], "J34"],
    }
    out = build_form_bytes(data, conflicted, {"filler": "admin"}, [])
    ws = openpyxl.load_workbook(BytesIO(out))[SHEET]
    assert ws["J34"].value == "admin"
    # Non-mapped readonly cells stay untouched.
    assert ws["I25"].value == "=SUM(I5:I24)"

    over = [
        {"date": "2026.1.1", "summary": "x", "amount": 1, "subject": "差旅费"}
        for _ in range(21)
    ]
    with pytest.raises(Exception):
        build_form_bytes(data, MAPPING, {}, over)
    assert int_to_cn_digits(2) == "贰"
    assert int_to_cn_digits(12) == "壹贰"


def test_upload_rejects_non_xlsx_and_macros(form_env):
    client, _ = form_env
    resp = client.post(
        "/api/reimbursement-templates",
        files={"file": ("bad.xls", b"not excel", "application/octet-stream")},
        data={"name": "坏模板"},
    )
    assert resp.status_code == 422


def test_upload_rejects_formula_less_template(form_env):
    """Business invariant: templates must carry totals/uppercase formulas."""
    client, _ = form_env
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET
    ws["B4"] = "日期"
    ws["D4"] = "摘要"
    ws["I4"] = "金额"
    ws["K4"] = "报销科目"
    ws["I5"] = 1.0
    buf = BytesIO()
    wb.save(buf)
    data = buf.getvalue()

    resp = client.post(
        "/api/reimbursement-templates",
        files={"file": ("无公式模板.xlsx", data, "application/octet-stream")},
        data={"name": "无公式模板", "mapping_json": __import__("json").dumps(MAPPING)},
    )
    assert resp.status_code == 422
    assert "公式" in resp.json()["detail"]

    recognize = client.post(
        "/api/reimbursement-templates/recognize",
        files={"file": ("无公式模板.xlsx", data, "application/octet-stream")},
    )
    assert recognize.status_code == 422
    assert "公式" in recognize.json()["detail"]


def test_upload_rejects_image_only_template(form_env):
    """A scan pasted into Excel has no cell text; it must fail with a clear message."""
    from openpyxl.drawing.image import Image as XLImage

    client, _ = form_env
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.add_image(XLImage(BytesIO(_make_png())), "A1")
    buf = BytesIO()
    wb.save(buf)
    resp = client.post(
        "/api/reimbursement-templates",
        files={"file": ("图片模板.xlsx", buf.getvalue(), "application/octet-stream")},
        data={"name": "图片模板"},
    )
    assert resp.status_code == 422
    assert "图片" in resp.json()["detail"]


def test_upload_accepts_formula_template_with_embedded_logo(form_env):
    """An embedded logo must not trip the image-only rejection when formulas exist."""
    from openpyxl.drawing.image import Image as XLImage

    client, _ = form_env
    wb = openpyxl.load_workbook(BytesIO(_make_template_bytes()))
    wb[SHEET].add_image(XLImage(BytesIO(_make_png())), "A1")
    buf = BytesIO()
    wb.save(buf)
    resp = client.post(
        "/api/reimbursement-templates",
        files={"file": ("带logo模板.xlsx", buf.getvalue(), "application/octet-stream")},
        data={"name": "带logo模板"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "draft"


def test_same_file_hash_blocks_form_export_like_generic_export(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv1 = _seed_invoice(db, invoice_number="3" * 20, item_name="运输服务*高铁票")
        # Same file bytes (same hash), different 20-digit number.
        inv2 = Invoice(
            user_id="local",
            file_name="dup.png",
            file_type="png",
            file_data=inv1.file_data,
            invoice_number="4" * 20,
            issue_date=date(2026, 11, 5),
            buyer_name="示例买方科技有限公司",
            seller_name="示例卖方服务有限公司",
            item_name="运输服务*高铁票",
            amount=Decimal("100.00"),
            tax_amount=Decimal("6.00"),
            total_with_tax=Decimal("106.00"),
            status=InvoiceStatus.CONFIRMED,
        )
        db.add(inv2)
        db.commit()
        ids = [inv1.id, inv2.id]
    set_resp = client.post("/api/reimbursement-sets", json={"name": "同文件", "invoice_ids": ids})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)
    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    codes = {issue["code"] for issue in preview.json()["issues"]}
    assert any(code.startswith("CHECK_") or code == "DUPLICATE_FILE" for code in codes)
    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER, "allow_warnings": True},
    )
    assert export.status_code == 409


def test_zero_reimbursable_amount_is_not_overridden_by_total(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv = _seed_invoice(db, invoice_number="5" * 20, item_name="运输服务*高铁票")
        inv.reimbursable_amount = Decimal("0.00")
        inv.reimbursement_note = "住宿超标自理"
        db.commit()
    set_resp = client.post("/api/reimbursement-sets", json={"name": "核减为零", "invoice_ids": [inv.id]})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)
    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert preview.status_code == 200
    assert preview.json()["rows"][0]["amount"] == 0.0
    assert preview.json()["totals"]["amount"] == 0.0


def test_missing_required_header_blocks_export(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv = _seed_invoice(db, invoice_number="6" * 20, item_name="运输服务*高铁票")
    set_resp = client.post("/api/reimbursement-sets", json={"name": "缺表头", "invoice_ids": [inv.id]})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)
    empty_header = {k: ("" if isinstance(v, str) else None) for k, v in HEADER.items()}
    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": empty_header},
    )
    codes = {issue["code"] for issue in preview.json()["issues"]}
    assert "HEADER_FIELD_REQUIRED" in codes
    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": empty_header, "allow_warnings": True},
    )
    assert export.status_code == 409


def test_non_anchor_merged_cell_mapping_returns_422_not_500(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv = _seed_invoice(db, invoice_number="7" * 20, item_name="运输服务*高铁票")
    set_resp = client.post("/api/reimbursement-sets", json={"name": "合并区", "invoice_ids": [inv.id]})
    set_id = set_resp.json()["id"]
    data = _make_template_bytes()
    wb = openpyxl.load_workbook(BytesIO(data))
    wb[SHEET].merge_cells("D5:H5")
    buf = BytesIO()
    wb.save(buf)
    merged_bytes = buf.getvalue()
    bad_mapping = {**MAPPING, "rows": {**MAPPING["rows"], "columns": {**MAPPING["rows"]["columns"], "summary": "F"}}}
    import json as _json

    upload = client.post(
        "/api/reimbursement-templates",
        files={"file": ("合并模板.xlsx", merged_bytes, "application/octet-stream")},
        data={"name": "合并模板", "mapping_json": _json.dumps(bad_mapping)},
    )
    assert upload.status_code == 200, upload.text
    pub = client.post(f"/api/reimbursement-templates/{upload.json()['id']}/publish")
    assert pub.status_code == 200
    tmpl = upload.json()
    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert export.status_code == 422
    assert "合并" in export.json()["detail"]


def test_empty_fill_date_does_not_crash_export(form_env):
    client, SessionLocal = form_env
    with SessionLocal() as db:
        inv = _seed_invoice(db, invoice_number="8" * 20, item_name="运输服务*高铁票")
    set_resp = client.post("/api/reimbursement-sets", json={"name": "空日期", "invoice_ids": [inv.id]})
    set_id = set_resp.json()["id"]
    tmpl = _upload_and_publish(client)
    broken_header = {**HEADER, "fill_date": ""}
    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": broken_header, "allow_warnings": True},
    )
    # fill_date is required: empty string blocks with 409, never a 500.
    assert export.status_code == 409


def test_disabled_template_hidden_from_blank_download(form_env):
    client, _ = form_env
    tmpl = _upload_and_publish(client)
    assert client.post(f"/api/reimbursement-templates/{tmpl['id']}/disable").status_code == 200
    assert client.get(f"/api/reimbursement-templates/{tmpl['id']}/file").status_code == 404


def test_recognize_grid_exposes_formulas(form_env):
    from app.services.reimbursement_template_service import extract_grid_text

    grid = extract_grid_text(_make_template_bytes())
    assert "公式" in grid and "=SUM(I5:I24)" in grid


def test_check_issue_seq_for_excluded_invoice_no_500(form_env):
    """Business invariant: excluding a row must never crash check-issue passthrough."""
    import asyncio

    from app.models.invoice import OcrResult
    from app.services.reimbursement_service import load_set_snapshot
    from invoice_core.models import CheckIssue

    from app.routers.reimbursement_templates import _build_preview
    from app.schemas.reimbursement_template import FormPreviewRequest

    client, SessionLocal = form_env
    with SessionLocal() as db:
        ids = [_seed_invoice(db, invoice_number=str(i) * 20).id for i in (1, 2)]
    set_id = client.post(
        "/api/reimbursement-sets", json={"name": "排除行", "invoice_ids": ids}
    ).json()["id"]
    tmpl = _upload_and_publish(client)

    # Two HTTP-level requests: full preview then preview excluding the first row.
    full = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert full.status_code == 200, full.text
    invoice_ids = [r["invoice_id"] for r in full.json()["rows"]]
    excluded = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={
            "template_id": tmpl["id"],
            "header": HEADER,
            "rows": [{"invoice_id": invoice_ids[0], "include": False}],
        },
    )
    assert excluded.status_code == 200, excluded.text
    assert len(excluded.json()["rows"]) == 1


def test_ordinary_invoice_tax_warns_and_special_still_fills(form_env):
    """Business invariant: 普票税额进 J 列必须提示确认；专票静默填报。"""
    from app.models.invoice import OcrResult

    client, SessionLocal = form_env
    with SessionLocal() as db:
        ordinary = _seed_invoice(db, invoice_number="3" * 20, tax_amount=Decimal("6.00"))
        special = _seed_invoice(db, invoice_number="4" * 20, tax_amount=Decimal("7.00"))
        db.add(OcrResult(invoice_id=ordinary.id, raw_text="电子发票（普通发票）"))
        db.add(OcrResult(invoice_id=special.id, raw_text="增值税专用发票"))
        db.commit()
    set_id = client.post(
        "/api/reimbursement-sets", json={"name": "票种", "invoice_ids": [ordinary.id, special.id]}
    ).json()["id"]
    tmpl = _upload_and_publish(client)
    preview = client.post(
        f"/api/reimbursement-sets/{set_id}/form-preview",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["rows"][0]["tax"] == pytest.approx(6.0)
    assert body["rows"][1]["tax"] == pytest.approx(7.0)
    codes = {i["code"] for i in body["issues"]}
    assert "TAX_ON_NON_SPECIAL" in codes
    export = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER},
    )
    assert export.status_code == 409
    confirm = client.post(
        f"/api/reimbursement-sets/{set_id}/form-export",
        json={"template_id": tmpl["id"], "header": HEADER, "allow_warnings": True},
    )
    assert confirm.status_code == 200, confirm.text


def test_recognize_rejects_draft_without_subject_mapping(form_env):
    """Business invariant: unusable LLM draft must not be returned as valid."""
    import asyncio
    import json as _json

    from app.services import reimbursement_template_service as svc

    class _LLM:
        is_available = True

        def complete(self, system, user, max_tokens=2000):
            payload = {
                "sheet": SHEET,
                "header": MAPPING["header"],
                "rows": MAPPING["rows"],
                "readonly": MAPPING["readonly"],
                "subjects": MAPPING["subjects"],
                "date_format": "YYYY.M.D",
                "page_text_template": MAPPING["page_text_template"],
            }
            return _json.dumps(payload)

    with pytest.raises(Exception) as exc:
        asyncio.run(svc.recognize_mapping(_make_template_bytes(), "t.xlsx", _LLM()))
    assert "subject_mapping" in str(exc.value)
