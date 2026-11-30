"""Conservative OCR text polishing through the active LLM provider.

The provider is the same one used by invoice parsing, so in VOS mode this goes
through V-Scheduler with the caller's token. Output is guarded against the two
most damaging failure modes: dropped numbers and aggressive rewriting.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional

from app.config import get_settings
from app.services.llm_service import get_llm_service
from app.services.vos_token import reset_vos_token, set_vos_token

logger = logging.getLogger(__name__)

MODE_CLEAN = "clean"
MAX_POLISH_CHARS = 20_000
CHUNK_CHARS = 1_200
MIN_RATIO = 0.6
MAX_RATIO = 1.6

_NUMBER_RE = re.compile(r"\d+(?:[.,，]\d+)*")
_CODE_FENCE_RE = re.compile(r"^```(?:text|txt|markdown|md)?\s*|\s*```$", re.IGNORECASE)

SYSTEM_PROMPT = """你是一名严谨的中文文档校对员。你的任务只是修复 OCR 识别造成的文字问题：
- 修正明显错别字、形近字错误
- 删除字间多余空格，修复错误断行
- 修复重复字和明显标点错误
- 保持原有段落结构

严格禁止：
- 改写句子、调整语序或润色文风
- 增加、删除或总结任何业务信息
- 修改数字、金额、日期、编号、人名、公司名、地址
- 添加解释、标题或 Markdown 代码块

直接输出校对后的纯文本。"""


class PolishRequestError(ValueError):
    """The caller supplied text that cannot be polished."""


class PolishUnavailableError(RuntimeError):
    """No LLM provider is configured or reachable."""


@dataclass
class PolishResult:
    text: str
    changed: bool
    provider: Optional[str]
    model: Optional[str]
    chunks: int
    warnings: List[str] = field(default_factory=list)
    elapsed_ms: int = 0


def polish_text(
    text: str,
    mode: str = MODE_CLEAN,
    access_token: Optional[str] = None,
) -> PolishResult:
    """Polish OCR text while preserving numbers and business facts."""
    cleaned_input = text.strip()
    if not cleaned_input:
        raise PolishRequestError("文本内容为空")
    if len(cleaned_input) > MAX_POLISH_CHARS:
        raise PolishRequestError(f"文本过长，最多支持 {MAX_POLISH_CHARS} 字符")
    if mode != MODE_CLEAN:
        raise PolishRequestError("当前仅支持保守润色模式")

    llm_service = get_llm_service()
    provider_name = llm_service.get_active_provider_name()
    if not provider_name or not llm_service.is_available:
        raise PolishUnavailableError("未配置可用的大模型，请先在引擎与设置中配置")

    settings = get_settings()
    _api_key, model, _base_url = settings.get_provider_credentials(provider_name)

    started = time.perf_counter()
    chunks = _split_chunks(cleaned_input)
    polished_chunks: List[str] = []
    warnings: List[str] = []

    handle = set_vos_token(access_token)
    try:
        for index, chunk in enumerate(chunks, start=1):
            try:
                response = llm_service.complete(
                    SYSTEM_PROMPT,
                    _build_user_prompt(chunk),
                    max_tokens=_chunk_max_tokens(chunk),
                )
                candidate = _clean_response(response)
                accepted, reason = _accept_chunk(chunk, candidate)
                if accepted:
                    polished_chunks.append(candidate)
                else:
                    polished_chunks.append(chunk)
                    warnings.append(f"第 {index} 段未通过安全校验（{reason}），已保留原文")
            except Exception as exc:
                logger.warning("polish chunk %s failed: %s", index, exc)
                polished_chunks.append(chunk)
                warnings.append(f"第 {index} 段润色失败，已保留原文")
    finally:
        reset_vos_token(handle)

    polished = "\n".join(polished_chunks)
    return PolishResult(
        text=polished,
        changed=polished != cleaned_input,
        provider=provider_name,
        model=model or None,
        chunks=len(chunks),
        warnings=warnings,
        elapsed_ms=int((time.perf_counter() - started) * 1000),
    )


def _build_user_prompt(chunk: str) -> str:
    return f"请校对下面的文本，只返回校对结果，不要添加任何说明：\n<text>\n{chunk}\n</text>"


def _split_chunks(text: str) -> List[str]:
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    for line in text.splitlines():
        line_len = len(line) + 1
        if current and current_len + line_len > CHUNK_CHARS:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        if line_len > CHUNK_CHARS:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            chunks.extend(line[pos : pos + CHUNK_CHARS] for pos in range(0, len(line), CHUNK_CHARS))
            continue
        current.append(line)
        current_len += line_len

    if current:
        chunks.append("\n".join(current))
    return chunks or [text]


def _chunk_max_tokens(chunk: str) -> int:
    return max(800, min(4000, int(len(chunk) * 1.5)))


def _clean_response(response: str) -> str:
    cleaned = response.strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    for prefix in ("润色后：", "校对后：", "校对结果：", "修改后："):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    return cleaned


def _accept_chunk(original: str, candidate: str) -> tuple[bool, str]:
    if not candidate:
        return False, "返回为空"
    ratio = len(candidate) / max(1, len(original))
    if ratio < MIN_RATIO or ratio > MAX_RATIO:
        return False, "长度变化异常"

    original_numbers = {_normalise_number(token) for token in _NUMBER_RE.findall(original)}
    candidate_numbers = {_normalise_number(token) for token in _NUMBER_RE.findall(candidate)}
    if original_numbers - candidate_numbers:
        return False, "数字或编号发生变化"
    if candidate_numbers - original_numbers:
        return False, "出现原文没有的数字"
    return True, ""


def _normalise_number(token: str) -> str:
    normalised = unicodedata.normalize("NFKC", token)
    return re.sub(r"[,，\s]", "", normalised)


__all__ = [
    "MAX_POLISH_CHARS",
    "MODE_CLEAN",
    "PolishRequestError",
    "PolishResult",
    "PolishUnavailableError",
    "polish_text",
]
