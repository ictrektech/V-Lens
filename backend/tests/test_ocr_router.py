"""Auto routing and quality-gate behaviour, independent of any real model."""

from __future__ import annotations

import asyncio
import pytest

from app.services import ocr_local, ocr_router
from app.services.ocr_catalog import BUNDLED_MODEL
from app.services.ocr_local import LocalModel


def model(
    model_id: str,
    role: str,
    *,
    capabilities: set[str] | None = None,
    ready: bool = True,
    hot: bool = False,
    source: str = "local",
) -> LocalModel:
    return LocalModel(
        model_id=model_id,
        name=model_id,
        role=role,
        capabilities=frozenset(capabilities or {"printed"}),
        vram_gb=0.0,
        scheduler_model=f"manual/{model_id}",
        ready=ready,
        hot=hot,
        source=source,
    )


THREE_TIERS = [
    model("fast", "fast"),
    model("standard", "standard", capabilities={"printed", "tables"}),
    model("precise", "precise", capabilities={"printed", "tables", "handwriting"}),
]


def test_single_clean_page_starts_fast():
    assert ocr_router.start_role(ocr_router.Task(pages=1)) == "fast"


@pytest.mark.parametrize(
    "task",
    [
        ocr_router.Task(pages=5),
        ocr_router.Task(pages=1, blurry=True),
        ocr_router.Task(pages=20, blurry=True, low_resolution=True),
        ocr_router.Task(pages=5, blurry=True, hint="tables"),
    ],
)
def test_routing_always_starts_cheap(task):
    """Complexity guesses no longer pay for expensive tiers up front."""
    assert ocr_router.start_role(task) == "fast"


def test_plan_walks_roles_upward_and_never_down():
    plan = ocr_router.plan(ocr_router.Task(pages=5), THREE_TIERS)
    assert [item.model_id for item in plan.chain] == ["fast", "standard", "precise"]
    assert plan.role == "fast"


def test_missing_start_role_is_reported_and_skipped():
    plan = ocr_router.plan(ocr_router.Task(pages=1), THREE_TIERS[1:])
    assert plan.chain[0].model_id == "standard"
    assert "快速" in plan.reason
    assert "fast" in plan.missing


def test_no_ready_candidate_is_a_typed_error():
    with pytest.raises(ocr_router.RouteError) as error:
        ocr_router.plan(ocr_router.Task(), [model("fast", "fast", ready=False)])
    assert error.value.code == "OCR_NO_MODEL_READY"


def test_manual_pin_is_exactly_one_model():
    plan = ocr_router.plan(ocr_router.Task(pages=20), THREE_TIERS, manual_model="fast")
    assert [item.model_id for item in plan.chain] == ["fast"]


def test_manual_unknown_model_is_rejected():
    with pytest.raises(ocr_router.RouteError) as error:
        ocr_router.plan(ocr_router.Task(), THREE_TIERS, manual_model="glm-ocr")
    assert error.value.code == "OCR_MODEL_NOT_READY"


def test_manual_worker_alias_is_carried_through():
    plan = ocr_router.plan(
        ocr_router.Task(), THREE_TIERS, manual_model="manual/precise--edge"
    )
    assert plan.chain[0].scheduler_model == "manual/precise--edge"


def test_capability_hint_skips_models_without_it():
    plan = ocr_router.plan(ocr_router.Task(hint="tables"), THREE_TIERS)
    assert plan.chain[0].model_id == "standard"


def test_capability_hint_never_empties_the_chain():
    models = [model("fast", "fast"), model("standard", "standard")]
    plan = ocr_router.plan(ocr_router.Task(hint="handwriting"), models)
    # No model claims handwriting, so the whole chain is kept and the gate
    # decides from evidence whether an upgrade can help.
    assert [item.model_id for item in plan.chain] == ["fast", "standard"]
    assert "handwriting" in plan.reason


def test_hot_model_wins_inside_the_same_role():
    models = [
        model("cold", "fast"),
        model("warm", "fast", hot=True),
    ]
    plan = ocr_router.plan(ocr_router.Task(), models)
    assert plan.chain[0].model_id == "warm"


def test_fallback_is_last_and_only_once():
    models = [
        model("fast", "fast"),
        model("fallback", "fallback", source="bundled"),
    ]
    plan = ocr_router.plan(ocr_router.Task(), models)
    assert [item.model_id for item in plan.chain] == ["fast", "fallback"]


def page(**overrides) -> ocr_router.PageMetrics:
    payload = dict(
        index=0,
        text="发票号码 12345678 价税合计 100.00",
        confidence=90.0,
        low_conf_ratio=0.0,
        line_count=4,
        has_boxes=True,
        y_disorder=0.0,
        scored_lines=4,
    )
    payload.update(overrides)
    return ocr_router.PageMetrics(**payload)


def test_page_gate_classifies_hard_soft_and_ok():
    assert ocr_router.page_verdict(page()) == ("ok", "")
    assert ocr_router.page_verdict(page(text="", line_count=0, scored_lines=0))[0] == "hard"
    assert ocr_router.page_verdict(page(text="短"))[0] == "soft"
    assert ocr_router.page_verdict(page(confidence=40.0))[0] == "hard"
    assert ocr_router.page_verdict(page(low_conf_ratio=0.6))[0] == "hard"
    assert ocr_router.page_verdict(page(y_disorder=0.8))[0] == "soft"


def test_vision_page_without_scores_does_not_fail_on_confidence():
    metrics = page(confidence=0.0, low_conf_ratio=0.0, scored_lines=0, has_boxes=False)
    assert ocr_router.page_verdict(metrics) == ("ok", "")


def test_text_layer_pages_are_accepted_without_ocr():
    text_layer = page(text="电子发票 内容", line_count=0, source="text_layer")
    assert ocr_router.page_verdict(text_layer) == ("ok", "")
    empty = page(text=" ", line_count=0, source="text_layer")
    assert ocr_router.page_verdict(empty)[0] == "hard"


FULL_FIELDS = {
    "invoice_number": "123",
    "issue_date": "2026-01-01",
    "total_with_tax": "100.00",
    "buyer_name": "A",
    "buyer_tax_id": "1",
    "seller_name": "B",
    "seller_tax_id": "2",
    "item_name": "服务",
}

# The document gate takes its field sets from the caller; these mirror the
# invoice domain's choices so the gate behaviour stays testable here.
KEY_FIELDS = tuple(FULL_FIELDS)
NUMERIC_FIELDS = ("total_with_tax", "amount", "tax_amount")


def test_complete_document_passes():
    verdict = ocr_router.document_verdict(
        FULL_FIELDS, 92.0, key_fields=KEY_FIELDS, numeric_fields=NUMERIC_FIELDS
    )
    assert verdict.ok and not verdict.escalate


def test_traced_missing_field_does_not_escalate():
    """The pattern is in the raw text: the extractor lost it, not the model."""
    fields = {**FULL_FIELDS, "invoice_number": None}
    verdict = ocr_router.document_verdict(
        fields,
        88.0,
        key_fields=KEY_FIELDS,
        numeric_fields=NUMERIC_FIELDS,
        field_traces=("invoice_number",),
    )
    assert not verdict.escalate
    assert verdict.traced == ("invoice_number",)
    assert "未提取" in verdict.reason


def test_missing_field_without_trace_does_not_escalate():
    fields = {**FULL_FIELDS, "seller_name": None}
    verdict = ocr_router.document_verdict(
        fields, 88.0, key_fields=KEY_FIELDS, numeric_fields=NUMERIC_FIELDS
    )
    assert not verdict.escalate
    assert "票面本身缺项" in verdict.reason


def test_missing_field_with_low_confidence_escalates():
    fields = {**FULL_FIELDS, "total_with_tax": None}
    verdict = ocr_router.document_verdict(
        fields, 55.0, key_fields=KEY_FIELDS, numeric_fields=NUMERIC_FIELDS
    )
    assert verdict.escalate


def test_invalid_amount_escalates_even_when_present():
    fields = {**FULL_FIELDS, "total_with_tax": "壹佰元"}
    verdict = ocr_router.document_verdict(
        fields, 95.0, key_fields=KEY_FIELDS, numeric_fields=NUMERIC_FIELDS
    )
    assert verdict.escalate
    assert "total_with_tax" in verdict.reason


def test_output_features_detect_missing_printed_evidence():
    ok = ocr_router.output_features([page(text="开票日期 2026年1月1日 价税合计 ¥100.00")])
    assert ok == ()
    suspect = ocr_router.output_features([page(text="一些没有金额和日期的文字")])
    assert suspect == ("no_amount", "no_date")


def test_missing_printed_features_escalate():
    """No amount and no date in the output is a misread, not a blank invoice."""
    fields = {**FULL_FIELDS, "invoice_number": None, "issue_date": None}
    verdict = ocr_router.document_verdict(
        fields,
        None,
        key_fields=KEY_FIELDS,
        numeric_fields=NUMERIC_FIELDS,
        output_features=("no_date",),
    )
    assert verdict.escalate
    assert "开票日期" in verdict.reason

    # Features intact: one missing field stays a blank-spot verdict —
    # re-running cannot recover a field the page never printed.
    single = ocr_router.document_verdict(
        {**FULL_FIELDS, "issue_date": None},
        None,
        key_fields=KEY_FIELDS,
        numeric_fields=NUMERIC_FIELDS,
    )
    assert not single.escalate


def test_missing_field_with_unknown_confidence_is_accepted():
    fields = {**FULL_FIELDS, "seller_name": None}
    verdict = ocr_router.document_verdict(
        fields, None, key_fields=KEY_FIELDS, numeric_fields=NUMERIC_FIELDS
    )
    assert not verdict.escalate
    assert "票面本身缺项" in verdict.reason


def test_manual_selection_never_escalates():
    fields = {**FULL_FIELDS, "invoice_number": None}
    verdict = ocr_router.document_verdict(
        fields,
        50.0,
        key_fields=KEY_FIELDS,
        numeric_fields=NUMERIC_FIELDS,
        manual=True,
    )
    assert not verdict.escalate
    assert not verdict.ok


def test_next_model_skips_used_models():
    plan = ocr_router.plan(ocr_router.Task(), THREE_TIERS)
    assert ocr_router.next_model(plan, ["fast"]).model_id == "standard"
    assert ocr_router.next_model(plan, ["fast", "standard", "precise"]) is None


def test_merge_replaces_only_requested_pages():
    first = {0: page(index=0), 1: page(index=1, confidence=80.0)}
    second = {1: page(index=1, confidence=95.0)}
    merged = ocr_router.merge_page_results(first, second, {1})
    assert merged[0].confidence == 90.0
    assert merged[1].confidence == 95.0


class FakeSettings:
    def __init__(self, **overrides):
        self.ocr_service_url = ""
        self.vos_mode = True
        self.v_scheduler_base_url = "http://scheduler:8080/v1"
        self.v_scheduler_ocr_model = "manual/paddleocr-vl"
        self.v_scheduler_ocr_override_model = ""
        self.ocr_ollama_api_url = "http://ollama:11434"
        self.v_scheduler_ocr_upstream_url = "http://ollama:11434/v1"
        for key, value in overrides.items():
            setattr(self, key, value)

    def ocr_uses_v_scheduler(self) -> bool:
        return bool(
            self.vos_mode
            and self.v_scheduler_base_url
            and (self.v_scheduler_ocr_override_model or self.v_scheduler_ocr_model)
        )


@pytest.fixture(autouse=True)
def clear_local_cache():
    ocr_local.clear_cache()
    yield
    ocr_local.clear_cache()


def test_local_models_only_include_installed_tags(monkeypatch):
    monkeypatch.setattr(
        ocr_local, "ollama_tags", lambda settings=None, force=False: {"paddleocr-vl:latest", "deepseek-ocr:3b"}
    )
    found = ocr_local.local_models(FakeSettings())
    assert [item.model_id for item in found] == ["paddleocr-vl-1.6", "deepseek-ocr"]
    assert found[0].scheduler_model == "manual/paddleocr-vl"
    assert found[1].scheduler_model == "manual/deepseek-ocr:3b"


def test_auto_uses_configured_ocr_when_local_ollama_does_not_own_the_alias(monkeypatch):
    monkeypatch.setattr(
        ocr_local, "ollama_tags", lambda settings=None, force=False: {"glm-ocr:q8_0"}
    )
    settings = FakeSettings(
        v_scheduler_ocr_model="manual/v-lens-ocr",
        v_scheduler_ocr_upstream_url="http://v-lens:18080/api/ocr",
    )
    found = ocr_local.local_models(settings)
    plan = ocr_router.plan(ocr_router.Task(), found)
    assert [item.scheduler_model for item in found] == ["manual/v-lens-ocr"]
    assert plan.first.scheduler_model == "manual/v-lens-ocr"


def test_local_probe_failure_keeps_configured_model(monkeypatch):
    monkeypatch.setattr(ocr_local, "ollama_tags", lambda settings=None, force=False: None)
    found = ocr_local.local_models(FakeSettings())
    assert len(found) == 1
    assert found[0].scheduler_model == "manual/paddleocr-vl"
    assert found[0].ready


def test_local_models_include_pinned_node_even_when_not_in_catalog(monkeypatch):
    monkeypatch.setattr(ocr_local, "ollama_tags", lambda settings=None, force=False: set())
    settings = FakeSettings(v_scheduler_ocr_override_model="manual/deepseek-ocr--edge")
    found = ocr_local.local_models(settings)
    assert found[0].scheduler_model == "manual/deepseek-ocr--edge"


def test_standalone_uses_bundled_fallback_only(monkeypatch):
    monkeypatch.setattr(ocr_local, "ollama_tags", lambda settings=None, force=False: set())
    settings = FakeSettings(vos_mode=False)
    found = ocr_local.local_models(settings)
    assert [item.model_id for item in found] == [BUNDLED_MODEL.id]
    assert found[0].scheduler_model == BUNDLED_MODEL.id


def test_registration_matches_only_the_local_ollama_runtime(monkeypatch):
    monkeypatch.setattr(
        ocr_local, "ollama_tags", lambda settings=None, force=False: {"paddleocr-vl:latest", "deepseek-ocr:3b"}
    )
    assert ocr_local.registration_models(FakeSettings()) == [
        ("paddleocr-vl", "PaddleOCR-VL 1.6"),
        ("deepseek-ocr:3b", "DeepSeek-OCR 3B"),
    ]
    remote = FakeSettings(v_scheduler_ocr_upstream_url="http://10.0.0.9:42430/v1")
    assert ocr_local.registration_models(remote) == []


def test_recent_use_marks_the_instance_hot(monkeypatch):
    monkeypatch.setattr(
        ocr_local, "ollama_tags", lambda settings=None, force=False: {"paddleocr-vl:latest", "deepseek-ocr:3b"}
    )
    ocr_local.mark_used("manual/deepseek-ocr:3b")
    found = {item.model_id: item for item in ocr_local.local_models(FakeSettings())}
    assert found["deepseek-ocr"].hot is True
    assert found["paddleocr-vl-1.6"].hot is False

    ocr_local.clear_cache()
    found = {item.model_id: item for item in ocr_local.local_models(FakeSettings())}
    assert found["deepseek-ocr"].hot is False
