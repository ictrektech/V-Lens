"""Tests for conservative text polishing."""

from __future__ import annotations

import pytest

import app.services.document_polish_service as polish_module
from app.services.document_polish_service import (
    PolishRequestError,
    PolishUnavailableError,
    polish_text,
)
from app.services.vos_token import get_vos_token


class _FakeLLM:
    def __init__(self, responses, available=True):
        self.responses = list(responses)
        self.available = available
        self.calls = 0
        self.seen_tokens = []

    @property
    def is_available(self):
        return self.available

    def get_active_provider_name(self):
        return "v_scheduler"

    def complete(self, system_prompt, user_prompt, max_tokens=1000):
        self.calls += 1
        self.seen_tokens.append(get_vos_token())
        if not self.responses:
            start = user_prompt.find("<text>\n") + len("<text>\n")
            end = user_prompt.rfind("\n</text>")
            return user_prompt[start:end]
        return self.responses.pop(0)


def test_polish_accepts_safe_text_and_passes_vos_token(monkeypatch):
    fake = _FakeLLM(["合同编号：A-2026-001，金额 12500.00 元。"])
    monkeypatch.setattr(polish_module, "get_llm_service", lambda: fake)

    result = polish_text(
        "合同编号 ： A-2026-001 ， 金额 12500.00 元。",
        access_token="vos-token",
    )

    assert result.text == "合同编号：A-2026-001，金额 12500.00 元。"
    assert result.changed is True
    assert result.provider == "v_scheduler"
    assert result.chunks == 1
    assert result.warnings == []
    assert fake.seen_tokens == ["vos-token"]


def test_polish_rejects_changed_number(monkeypatch):
    fake = _FakeLLM(["合同编号：A-2026-001，金额 15200.00 元。"])
    monkeypatch.setattr(polish_module, "get_llm_service", lambda: fake)

    original = "合同编号：A-2026-001，金额 12500.00 元。"
    result = polish_text(original)

    assert result.text == original
    assert result.changed is False
    assert any("数字" in warning for warning in result.warnings)


def test_polish_splits_long_text(monkeypatch):
    fake = _FakeLLM([])
    monkeypatch.setattr(polish_module, "get_llm_service", lambda: fake)

    text = "这是一段需要校对的中文文字。\n" * 300
    result = polish_text(text)

    assert result.chunks > 1
    assert fake.calls == result.chunks
    assert result.text.splitlines() == text.strip().splitlines()


def test_polish_requires_configured_provider(monkeypatch):
    fake = _FakeLLM([], available=False)
    monkeypatch.setattr(polish_module, "get_llm_service", lambda: fake)

    with pytest.raises(PolishUnavailableError):
        polish_text("正常文本")


def test_polish_validates_input_and_mode(monkeypatch):
    fake = _FakeLLM([])
    monkeypatch.setattr(polish_module, "get_llm_service", lambda: fake)

    with pytest.raises(PolishRequestError):
        polish_text("")
    with pytest.raises(PolishRequestError):
        polish_text("正常文本", mode="rewrite")
