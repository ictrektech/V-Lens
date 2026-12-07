"""Local invoice recognition: fields and evidence, no workflow decisions."""

from __future__ import annotations

import asyncio

from app.services import invoice_service


BASE_FIELDS = {
    "invoice_number": "26442000000123456789",
    "invoice_code": "044001900111",
    "issue_date": "2026-12-01",
    "buyer_name": "北京甲公司",
    "buyer_tax_id": "91110101MA01ABCD1X",
    "seller_name": "中国电信",
    "seller_tax_id": "91440300MA02EFGH2Y",
    "item_name": "*信息技术服务*宽带充值",
    "amount": "102.76",
    "tax_rate": "6%",
    "tax_amount": "6.17",
    "total_with_tax": "108.93",
}


def result(fields, text="电子发票（普通发票）", confidence=96.0, pages=1):
    return invoice_service.OcrPipelineResult(
        raw_text=text,
        confidence=confidence,
        fields=fields,
        lines=[],
        routing={"mode": "auto", "reason": "fixture", "task": {"pages": pages}},
        model_id="paddleocr-vl",
    )


def test_detects_title():
    assert invoice_service.detect_invoice_type("电子发票（增值税专用发票）", {}) == "专用发票"
    assert invoice_service.detect_invoice_type("增值税电子普通发票", {}) == "普通发票"
    assert invoice_service.detect_invoice_type("红字发票", {}) == "红字发票"
    assert invoice_service.detect_invoice_type("发票", {"total_with_tax": "-108.93"}) == "红字发票"
    assert invoice_service.detect_invoice_type("", {}) is None


def test_local_recognition_never_calls_an_llm(monkeypatch):
    calls = {"llm": 0}

    async def pipeline(_file_data, _file_type, **kwargs):
        assert kwargs.get("llm_task") is None
        assert kwargs.get("access_token") == "fixture-token"
        assert kwargs.get("ocr_model") == "manual/paddleocr-vl"
        assert kwargs.get("ocr_mode") == "manual"
        return result(dict(BASE_FIELDS), pages=2)

    def llm(*_args, **_kwargs):
        calls["llm"] += 1
        return {}

    monkeypatch.setattr(invoice_service, "run_ocr_pipeline", pipeline)
    monkeypatch.setattr(invoice_service, "_run_llm_vision", llm)
    payload = asyncio.run(
        invoice_service.extract_invoice_local(b"%PDF-1.4", "pdf", "fixture-token", "manual/paddleocr-vl")
    )

    assert calls["llm"] == 0
    assert payload["invoice"]["invoice_number"] == "26442000000123456789"
    assert payload["invoice"]["invoice_code"] == "044001900111"
    assert payload["invoice"]["invoice_type"] == "普通发票"
    assert payload["invoice"]["is_red"] is False
    assert payload["invoice"]["page_count"] == 2
    assert payload["confidence"] == 0.96
    assert payload["missing_fields"] == []


def test_missing_fields_are_evidence_not_a_decision(monkeypatch):
    async def pipeline(_file_data, _file_type, **_kwargs):
        return result({**BASE_FIELDS, "seller_tax_id": None, "invoice_number": None})

    monkeypatch.setattr(invoice_service, "run_ocr_pipeline", pipeline)

    payload = asyncio.run(invoice_service.extract_invoice_local(b"img", "jpg"))

    assert "seller_tax_id" in payload["missing_fields"]
    assert "invoice_number" in payload["missing_fields"]
    assert "needs_llm" not in payload


def test_low_confidence_is_reported_as_is(monkeypatch):
    async def pipeline(_file_data, _file_type, **_kwargs):
        return result(dict(BASE_FIELDS), confidence=41.0)

    monkeypatch.setattr(invoice_service, "run_ocr_pipeline", pipeline)

    payload = asyncio.run(invoice_service.extract_invoice_local(b"img", "png"))

    assert payload["confidence"] == 0.41
    assert payload["confidence_percent"] == 41.0
    assert "needs_llm" not in payload
