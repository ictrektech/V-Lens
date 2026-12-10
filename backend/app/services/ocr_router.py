"""Deterministic Auto routing and quality gates for OCR.

Pure functions only: callers pass task features, the local candidate pool and
OCR output; this module decides which model to start with, when a result is
good enough, and when to escalate.  No network or database access, so the
matrix can be tested without a scheduler or real models.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from app.services.ocr_catalog import ROLE_LABELS, ROLE_ORDER
from app.services.ocr_local import LocalModel

MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class GateThresholds:
    """Quality-gate thresholds, tunable without touching the gate logic."""

    low_conf_page: float = 50.0  # whole-page confidence below this is a hard failure
    low_conf_ratio: float = 0.4  # share of low-confidence lines that is a hard failure
    missing_confidence: float = 70.0  # missing key fields plus confidence below this escalates
    y_disorder: float = 0.5  # layout order disorder that marks a page soft
    min_text_chars: int = 20  # fewer recognised characters marks a page soft


DEFAULT_THRESHOLDS = GateThresholds()


class RouteError(Exception):
    """No usable candidate, or a manual selection that cannot run."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


@dataclass(frozen=True)
class Task:
    pages: int = 1
    file_type: str = "image"
    low_resolution: bool = False
    blurry: bool = False
    hint: str = ""  # "", "tables", "handwriting", "multilingual"

    @property
    def label(self) -> str:
        if self.pages > 3:
            return f"{self.pages} 页文档"
        if self.pages > 1:
            return f"{self.pages} 页"
        if self.blurry or self.low_resolution:
            return "单页低质量图片"
        return "单页图片"


@dataclass(frozen=True)
class Plan:
    chain: tuple[LocalModel, ...]
    role: str
    task: Task
    reason: str
    missing: tuple[str, ...] = ()

    @property
    def first(self) -> LocalModel:
        return self.chain[0]


def start_role(task: Task) -> str:
    """Routing starts cheap; the expensive tiers are earned by evidence.

    The old prior guessed difficulty from image statistics (blur, page count)
    and paid precise-tier costs on guesses.  SAFE-Cascade-style routing starts
    at ``fast`` and escalates from what the cheap model actually produced —
    page gates and output features (``output_features``) carry that evidence.
    Capability hints still matter: ``plan()`` filters the chain, so a
    handwriting task reaches the handwriting models on the way up.
    """
    return "fast"


# Output-feature routing: a financial document always prints an amount and a
# date, in some formatting.  The cheap model's text is checked against that
# before spending a stronger model — missing features mean the read is
# suspect, not that the document lacks them.
_AMOUNT_RE = re.compile(r"(?:[¥￥]\s*\d|\d+[.,，]\d{2}|\d+元)")
_DATE_RE = re.compile(r"20\d{2}\s*[-/年.]\s*\d{1,2}")
_FEATURE_LABELS = {"no_amount": "金额", "no_date": "开票日期"}


def output_features(pages: Sequence[PageMetrics]) -> tuple[str, ...]:
    """Return the printed-document features missing from the OCR output."""
    text = "\n".join(page.text for page in pages)
    features = []
    if not _AMOUNT_RE.search(text):
        features.append("no_amount")
    if not _DATE_RE.search(text):
        features.append("no_date")
    return tuple(features)


def _order_per_role(models: Sequence[LocalModel], role: str) -> list[LocalModel]:
    """Every candidate of one tier, worker nodes first and the host last.

    A worker node is the point of Auto Plus: when the fleet serves a tier, its
    replicas run before the host so the host stays free.  Without nodes the
    list still carries the host model, which is the whole fallback.
    """
    pool = [model for model in models if model.role == role]
    pool.sort(key=lambda model: (not bool(model.node), not model.hot, model.model_id))
    return pool


def _capability_filter(models: Sequence[LocalModel], hint: str) -> list[LocalModel]:
    if not hint:
        return list(models)
    capable = [model for model in models if hint in model.capabilities]
    if not capable:
        return list(models)
    # The fallback role must stay in the chain even without the capability:
    # running on a weaker model is still better than returning nothing.
    return [model for model in models if hint in model.capabilities or model.role == "fallback"]


def plan(
    task: Task,
    models: Iterable[LocalModel],
    manual_model: str | None = None,
) -> Plan:
    """Build the candidate chain for one document.

    Auto walks roles upward from the difficulty prior and never downgrades.
    Manual pins exactly one model; the caller decides whether to escalate.
    """
    ready = [model for model in models if model.ready]
    if manual_model:
        selected = next(
            (
                model
                for model in ready
                if manual_model in (model.model_id, model.scheduler_model)
            ),
            None,
        )
        if selected is None and manual_model.startswith("manual/") and "--" in manual_model:
            # A pinned worker model is validated by the caller against the
            # scheduler; routing only carries it through.
            selected = LocalModel(
                model_id=manual_model,
                name=manual_model,
                role="standard",
                capabilities=frozenset({"printed"}),
                vram_gb=0.0,
                scheduler_model=manual_model,
                ready=True,
                hot=False,
                source="manual",
            )
        if selected is None:
            raise RouteError(
                "OCR_MODEL_NOT_READY",
                f"模型 {manual_model} 未在本机就绪，请先在节点页准备权重",
            )
        return Plan(
            chain=(selected,),
            role=selected.role,
            task=task,
            reason=f"手动指定：{selected.name}",
        )

    if not ready:
        raise RouteError(
            "OCR_NO_MODEL_READY",
            "本机没有可用的 OCR 模型，请先在节点页准备权重",
        )

    candidates = _capability_filter(ready, task.hint)
    first_role = start_role(task)
    missing: list[str] = []
    chain: list[LocalModel] = []
    start_index = ROLE_ORDER.index(first_role) if first_role in ROLE_ORDER else 0
    for role in ROLE_ORDER[start_index:]:
        picked = _order_per_role(candidates, role)
        if not picked:
            missing.append(role)
            continue
        for candidate in picked:
            # Identity is the alias, not the base model: a node replica and the
            # host serving the same model are two different attempts.
            if all(candidate.scheduler_model != item.scheduler_model for item in chain):
                chain.append(candidate)

    if not chain:
        raise RouteError(
            "OCR_NO_MODEL_READY",
            "本机没有满足任务要求的 OCR 模型，请先在节点页准备权重",
        )

    actual = chain[0].role
    capability_note = ""
    if task.hint and not any(task.hint in item.capabilities for item in chain):
        capability_note = f"，没有支持 {task.hint} 的模型，已用通用模型尝试"
    if actual != first_role:
        reason = (
            f"{task.label} · {ROLE_LABELS.get(first_role, first_role)}档未就绪，"
            f"改用{ROLE_LABELS.get(actual, actual)}档 {chain[0].name}"
        )
    else:
        reason = f"{task.label} · {ROLE_LABELS.get(actual, actual)}档 {chain[0].name}"
    reason += capability_note
    return Plan(
        chain=tuple(chain),
        role=actual,
        task=task,
        reason=reason,
        missing=tuple(missing),
    )


def next_model(plan_obj: Plan, used: Sequence[str]) -> LocalModel | None:
    for model in plan_obj.chain:
        if model.model_id not in used:
            return model
    return None


@dataclass(frozen=True)
class PageMetrics:
    index: int
    text: str
    confidence: float
    low_conf_ratio: float
    line_count: int
    has_boxes: bool
    y_disorder: float
    source: str = "ocr"  # ocr | text_layer
    scored_lines: int = 0


def page_verdict(metrics: PageMetrics, thresholds: GateThresholds = DEFAULT_THRESHOLDS) -> tuple[str, str]:
    """Classify one page as ``ok``, ``soft`` or ``hard``.

    Hard failures are model failures: retrying with a stronger model is worth
    the cost.  Soft failures need a second opinion before spending another run.
    Vision models return text without per-line confidence, so confidence rules
    only apply when the backend actually scored the lines.
    """
    text = metrics.text.strip()
    if metrics.source == "text_layer":
        return ("ok", "") if text else ("hard", "文本层为空")
    if not text and metrics.line_count == 0:
        return "hard", "空白页"
    if len(text) < thresholds.min_text_chars:
        return "soft", "识别文本过少"
    if metrics.scored_lines >= 3 and metrics.confidence < thresholds.low_conf_page:
        return "hard", "整页置信度过低"
    if metrics.scored_lines >= 3 and metrics.low_conf_ratio > thresholds.low_conf_ratio:
        return "hard", "低置信行占比过高"
    if metrics.has_boxes and metrics.y_disorder > thresholds.y_disorder:
        return "soft", "版面顺序异常"
    return "ok", ""


def _parse_number(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("¥", "").replace("￥", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class Verdict:
    ok: bool
    escalate: bool
    reason: str
    missing: tuple[str, ...] = ()
    # Missing key fields whose pattern is still visible in the raw text: the
    # extractor lost them, so re-running a stronger OCR model cannot help.
    traced: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.ok or not self.escalate


def document_verdict(
    fields: Mapping[str, object],
    confidence: float | None,
    *,
    key_fields: Sequence[str],
    numeric_fields: Sequence[str],
    output_features: Sequence[str] = (),
    field_traces: Sequence[str] = (),
    manual: bool = False,
    thresholds: GateThresholds = DEFAULT_THRESHOLDS,
) -> Verdict:
    """Decide whether the document-level OCR result is good enough.

    All evidence comes from the OCR output itself — no second channel.  A
    missing field alone is not proof of a weak model: the document may not
    contain it, or the field extractor may have dropped text the OCR actually
    read.  ``field_traces`` names the missing fields whose pattern is still
    visible in the raw text; those are extractor defects, not read failures,
    and escalating cannot fix them.
    """
    missing = tuple(field for field in key_fields if not fields.get(field))
    invalid = tuple(
        field
        for field in numeric_fields
        if fields.get(field) not in (None, "") and _parse_number(fields.get(field)) is None
    )
    if invalid:
        return Verdict(False, True, f"金额字段无法解析：{'、'.join(invalid)}", missing)
    if not missing:
        return Verdict(True, False, "")
    if manual:
        return Verdict(False, False, f"指定模型未识别关键字段：{'、'.join(missing)}", missing)

    # The pattern is on the page but the field extractor lost it: spending a
    # stronger model on the same text reproduces the same loss.
    traced = tuple(field for field in missing if field in field_traces)
    if traced:
        return Verdict(
            False,
            False,
            f"原文中可见但未提取：{'、'.join(traced)}，提取逻辑问题，不升级重读",
            missing,
            traced,
        )
    # The printed-feature check is the remaining read-failure evidence.  A
    # document that prints neither an amount nor a date is a misread, not a
    # blank spot — escalation can only help.
    if output_features:
        labels = "、".join(_FEATURE_LABELS.get(item, item) for item in output_features)
        return Verdict(
            False,
            True,
            f"输出缺少票面特征（{labels}），疑似漏读，改用下一档复核",
            missing,
        )
    if confidence is not None and confidence < thresholds.missing_confidence:
        return Verdict(False, True, f"关键字段缺失且置信度低（{confidence:.1f}）", missing)
    return Verdict(
        False,
        False,
        f"OCR 未读到：{'、'.join(missing)}，可能是票面本身缺项",
        missing,
    )


def merge_page_results(
    first: Mapping[int, PageMetrics],
    second: Mapping[int, PageMetrics],
    replaced: Iterable[int],
) -> dict[int, PageMetrics]:
    """Overlay upgraded pages on the first attempt, keeping page order."""
    merged = dict(first)
    for index in replaced:
        if index in second:
            merged[index] = second[index]
    return merged


__all__ = [
    "DEFAULT_THRESHOLDS",
    "MAX_ATTEMPTS",
    "GateThresholds",
    "PageMetrics",
    "Plan",
    "RouteError",
    "Task",
    "Verdict",
    "document_verdict",
    "merge_page_results",
    "next_model",
    "output_features",
    "page_verdict",
    "plan",
    "start_role",
]
