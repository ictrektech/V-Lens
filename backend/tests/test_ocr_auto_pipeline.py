"""Auto OCR pipeline: gating, escalation, merge and evidence, with fake models."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import current_user
from app.routers import ocr_auto
from app.services import invoice_service, ocr_local, ocr_router
from app.services.ocr_local import LocalModel
from app.services.ocr_service import PageOcr

GOOD_TEXT = """电子发票（普通发票）
发票号码：12345678901234567890
开票日期：2026年01月02日
购买方名称：北京甲公司
购买方纳税人识别号：91110101MA01ABCD1X
销售方名称：上海乙公司
销售方纳税人识别号：91310101MA02EFGH2Y
项目名称：技术服务费
价税合计（大写）：壹佰元整 （小写）¥100.00
合计 ¥100.00"""

NO_SELLER_TEXT = GOOD_TEXT.replace("销售方名称：上海乙公司\n", "").replace(
    "销售方纳税人识别号：91310101MA02EFGH2Y\n", ""
)


def local(model_id: str, role: str, capabilities: set[str] | None = None) -> LocalModel:
    return LocalModel(
        model_id=model_id,
        name=model_id,
        role=role,
        capabilities=frozenset(capabilities or {"printed"}),
        vram_gb=0.0,
        scheduler_model=f"manual/{model_id}",
        ready=True,
        hot=False,
        source="local",
    )


CANDIDATES = [
    local("fast", "fast"),
    local("standard", "standard", {"printed", "tables"}),
    local("precise", "precise", {"printed", "tables", "handwriting"}),
]


def page(index: int, text: str, confidence: float = 92.0, line_count: int = 10) -> PageOcr:
    return PageOcr(
        index=index,
        text=text,
        confidence=confidence,
        lines=[],
        low_conf_ratio=0.0,
        line_count=line_count,
        has_boxes=False,
        y_disorder=0.0,
    )


def llm_result(fields: dict):
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    future.set_result(fields)
    return future


def fake_plan(monkeypatch, models=None, manual=None, task=None):
    chosen = models or CANDIDATES

    def build(file_data, file_type, ocr_model, ocr_mode):
        plan = ocr_router.plan(
            task or ocr_router.Task(pages=1), chosen, manual or ocr_model
        )
        return plan, "manual" if (manual or ocr_model) else "auto"

    monkeypatch.setattr(invoice_service, "build_plan", build)


def test_clean_document_uses_one_fast_attempt(monkeypatch):
    fake_plan(monkeypatch)
    calls = []
    monkeypatch.setattr(
        invoice_service,
        "_attempt_pages",
        lambda data, kind, model, only: calls.append((model, only)) or [page(0, GOOD_TEXT)],
    )

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"image", "jpg", llm_task=llm_result({})
        )

    result = asyncio.run(run())
    assert calls == [("manual/fast", None)]
    assert result.routing["mode"] == "auto"
    assert result.routing["escalated"] is False
    assert result.routing["attempts"][0]["model"] == "fast"
    assert result.routing["verdict"]["ok"] is True
    assert result.fields["invoice_number"] == "12345678901234567890"
    assert result.model_id == "manual/fast"


def test_hard_page_escalates_only_that_page(monkeypatch):
    fake_plan(monkeypatch, task=ocr_router.Task(pages=2), models=CANDIDATES)
    calls = []
    first = [page(0, GOOD_TEXT), page(1, "", confidence=10.0, line_count=0)]

    def attempt(data, kind, model, only):
        calls.append((model, only))
        if model == "manual/fast":
            return first
        return [page(index, GOOD_TEXT) for index in sorted(only or {0, 1})]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"pdf", "pdf", llm_task=llm_result({})
        )

    result = asyncio.run(run())
    assert calls == [("manual/fast", None), ("manual/standard", {1})]
    assert result.routing["escalated"] is True
    assert result.routing["attempts"][1]["requested_pages"] == [2]
    assert result.model_id == "manual/standard"
    # Page 1 keeps the successful first-attempt output; only page 2 is upgraded.
    assert result.fields["invoice_number"] == "12345678901234567890"


def test_missing_field_with_llm_witness_escalates(monkeypatch):
    fake_plan(monkeypatch)
    calls = []
    texts = iter([NO_SELLER_TEXT, GOOD_TEXT])

    def attempt(data, kind, model, only):
        calls.append((model, only))
        return [page(0, next(texts))]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"image", "jpg", llm_task=llm_result({"seller_name": "上海乙公司"})
        )

    result = asyncio.run(run())
    assert len(calls) == 2
    assert result.routing["escalated"] is True
    assert "视觉模型读到" in result.routing["attempts"][1]["signals"][0]
    assert result.fields["seller_name"] == "上海乙公司"
    assert result.model_id == "manual/standard"


def test_missing_field_without_witness_is_accepted(monkeypatch):
    fake_plan(monkeypatch)
    calls = []

    def attempt(data, kind, model, only):
        calls.append(model)
        return [page(0, NO_SELLER_TEXT)]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"image", "jpg", llm_task=llm_result({})
        )

    result = asyncio.run(run())
    assert calls == ["manual/fast"]
    assert result.routing["escalated"] is False
    assert result.routing["verdict"]["escalate"] is False
    assert "票面本身缺项" in result.routing["verdict"]["reason"]


def test_worse_upgrade_is_rejected_and_first_attempt_kept(monkeypatch):
    fake_plan(monkeypatch)
    texts = iter([NO_SELLER_TEXT, "## <|sql_end|>"])

    def attempt(data, kind, model, only):
        return [page(0, next(texts), confidence=92.0)]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"image", "jpg", llm_task=llm_result({"seller_name": "上海乙公司"})
        )

    result = asyncio.run(run())
    assert result.routing["upgrade_rejected"] is True
    assert result.routing["escalated"] is False
    assert len(result.routing["attempts"]) == 2
    assert result.routing["attempts"][-1]["adopted"] is False
    assert result.model_id == "manual/fast"
    assert result.fields["invoice_number"] == "12345678901234567890"


def test_manual_pin_never_escalates(monkeypatch):
    fake_plan(monkeypatch, manual="precise")

    def attempt(data, kind, model, only):
        assert model == "manual/precise"
        return [page(0, NO_SELLER_TEXT)]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"image", "jpg", ocr_model="precise", llm_task=llm_result({"seller_name": "x"})
        )

    result = asyncio.run(run())
    assert result.routing["mode"] == "manual"
    assert result.routing["escalated"] is False
    assert len(result.routing["attempts"]) == 1
    assert result.routing["verdict"]["escalate"] is False


def test_no_ready_model_raises_typed_error(monkeypatch):
    monkeypatch.setattr(ocr_local, "local_models", lambda settings: [])
    monkeypatch.setattr(invoice_service, "_analyze_task", lambda data, kind: ocr_router.Task())

    with pytest.raises(ocr_router.RouteError) as error:
        invoice_service.build_plan(b"x", "jpg", None, "auto")
    assert error.value.code == "OCR_NO_MODEL_READY"


@pytest.mark.parametrize(
    ("ocr_model", "mode", "override", "expected"),
    [
        ("", "", "", ("auto", None)),
        ("", "auto", "manual/node", ("auto", None)),
        ("", "manual", "", ("manual", "manual/base")),
        ("deepseek-ocr", "auto", "", ("manual", "deepseek-ocr")),
        ("", "", "manual/node", ("manual", "manual/node")),
    ],
)
def test_mode_resolution(monkeypatch, ocr_model, mode, override, expected):
    monkeypatch.setattr(
        invoice_service,
        "settings",
        SimpleNamespace(
            v_scheduler_ocr_override_model=override,
            v_scheduler_ocr_model="manual/base",
        ),
    )
    assert invoice_service._resolve_mode(ocr_model, mode) == expected


def test_auto_snapshot_reports_roles_and_plan(monkeypatch):
    installed = [
        local("paddleocr-vl-1.6", "fast"),
        local("deepseek-ocr", "precise", {"printed", "tables", "handwriting"}),
    ]
    monkeypatch.setattr(ocr_local, "local_models", lambda settings: installed)
    monkeypatch.setattr(
        ocr_auto,
        "get_settings",
        lambda: SimpleNamespace(
            ocr_service_url="",
            ocr_uses_v_scheduler=lambda: True,
            v_scheduler_ocr_model="manual/paddleocr-vl",
            v_scheduler_ocr_override_model="",
        ),
    )
    snapshot = ocr_auto._snapshot()
    cards = {card["id"]: card for card in snapshot["models"]}
    assert cards["paddleocr-vl-1.6"]["ready"] is True
    assert cards["deepseek-ocr"]["ready"] is True
    assert cards["glm-ocr"]["ready"] is False
    assert snapshot["plan"]["model_id"] == "paddleocr-vl-1.6"
    assert [item["model_id"] for item in snapshot["plan"]["chain"]] == [
        "paddleocr-vl-1.6",
        "deepseek-ocr",
    ]
    assert snapshot["error"] is None


def test_auto_endpoint_is_wired(monkeypatch):
    monkeypatch.setattr(
        ocr_auto,
        "_snapshot",
        lambda: {"mode": "auto", "models": [], "plan": None, "error": None},
    )
    app = FastAPI()
    app.include_router(ocr_auto.router)
    app.dependency_overrides[current_user] = lambda: "test-user"
    try:
        with TestClient(app) as client:
            response = client.get("/api/ocr/auto")
        assert response.status_code == 200
        assert response.json()["mode"] == "auto"
    finally:
        app.dependency_overrides.clear()


def test_ocr_result_response_exposes_model_and_routing():
    from datetime import datetime

    from app.schemas.invoice import OcrResultResponse

    payload = OcrResultResponse.model_validate(
        {
            "id": 1,
            "invoice_id": 2,
            "model_id": "manual/deepseek-ocr:3b",
            "routing": {"mode": "auto", "escalated": True, "attempts": []},
            "created_at": datetime(2026, 1, 1),
        }
    )
    assert payload.model_id.endswith("deepseek-ocr:3b")
    assert payload.routing["escalated"] is True


def test_document_escalation_survives_page_upgrade(monkeypatch):
    """A page-level upgrade must not starve the witness-driven document slot."""
    monkeypatch.setattr(invoice_service.settings, "ocr_auto_max_attempts", 3)
    fake_plan(monkeypatch, task=ocr_router.Task(pages=2))
    calls = []
    # Attempt 1: page 2 is blank (hard) and the seller is missing everywhere.
    # Attempt 2 upgrades page 2 with standard but the seller is still missing,
    # so the document gate escalates to precise with its own candidate.
    def attempt(data, kind, model, only):
        calls.append((model, only))
        if model == "manual/precise":
            return [page(index, GOOD_TEXT) for index in sorted(only or {0, 1})]
        if model == "manual/standard":
            return [page(index, "复核中") for index in sorted(only or {0, 1})]
        return [page(0, NO_SELLER_TEXT), page(1, "", confidence=10.0, line_count=0)]

    monkeypatch.setattr(invoice_service, "_attempt_pages", attempt)

    async def run():
        return await invoice_service.run_ocr_pipeline(
            b"pdf", "pdf", llm_task=llm_result({"seller_name": "上海乙公司"})
        )

    result = asyncio.run(run())
    assert calls == [
        ("manual/fast", None),
        ("manual/standard", {1}),
        ("manual/precise", {1}),
    ]
    assert result.routing["escalated"] is True
    assert result.model_id == "manual/precise"
    assert result.fields["seller_name"] == "上海乙公司"


def test_gate_thresholds_are_tunable():
    metrics = ocr_router.PageMetrics(
        index=0,
        text="短文本",
        confidence=55.0,
        low_conf_ratio=0.0,
        line_count=2,
        has_boxes=False,
        y_disorder=0.0,
    )
    assert ocr_router.page_verdict(metrics) == ("soft", "识别文本过少")
    assert ocr_router.page_verdict(metrics, ocr_router.GateThresholds(min_text_chars=2)) == (
        "ok",
        "",
    )
