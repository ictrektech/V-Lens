"""OCR models served by V-Scheduler's managed Ollama runtime.

``CATALOG`` is the single source of truth for routing: role, capabilities and
resource profile.  ``MODELS`` keeps the historical ``(name, native, prompt)``
triple that the managed-OCR node code unpacks, derived from the catalog so the
two can never drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Role = Literal["fast", "standard", "precise", "fallback"]

ROLE_ORDER: tuple[str, ...] = ("fast", "standard", "precise", "fallback")
ROLE_LABELS = {
    "fast": "快速",
    "standard": "标准",
    "precise": "精细",
    "fallback": "兜底",
}


@dataclass(frozen=True)
class ModelMeta:
    id: str
    name: str
    native: str
    prompt: str
    role: Role
    capabilities: frozenset[str]
    vram_gb: float
    load_seconds: float
    page_seconds: float
    version: str
    enabled: bool = True
    # Ollama tag installed on the machine that runs V-Lens (the "local" runtime).
    local_tag: str = ""
    # Model id exposed under ``manual/`` when registered with V-Scheduler.
    local_model_id: str = ""


CATALOG: dict[str, ModelMeta] = {
    "paddleocr-vl-1.6": ModelMeta(
        id="paddleocr-vl-1.6",
        name="PaddleOCR-VL 1.6",
        native="hf.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF:latest",
        prompt="OCR:",
        role="fast",
        capabilities=frozenset({"printed", "multilingual"}),
        vram_gb=4.0,
        load_seconds=2.0,
        page_seconds=0.6,
        version="1.6",
        local_tag="paddleocr-vl:latest",
        local_model_id="paddleocr-vl",
    ),
    "glm-ocr": ModelMeta(
        id="glm-ocr",
        name="GLM-OCR",
        native="glm-ocr:q8_0",
        prompt="Text Recognition:",
        role="standard",
        capabilities=frozenset({"printed", "tables", "multilingual"}),
        vram_gb=6.0,
        load_seconds=6.0,
        page_seconds=1.2,
        version="q8_0",
        local_tag="glm-ocr:q8_0",
        local_model_id="glm-ocr:q8_0",
    ),
    "deepseek-ocr": ModelMeta(
        id="deepseek-ocr",
        name="DeepSeek-OCR 3B",
        native="deepseek-ocr:3b",
        # The GGUF model ships no chat template and only understands its own
        # grounding instruction; a generic OCR prompt makes it emit `<table>`
        # and stop.  This is its documented document-conversion prompt.
        prompt="<image>\n<|grounding|>Convert the document to markdown.",
        role="precise",
        capabilities=frozenset({"printed", "tables", "handwriting"}),
        vram_gb=8.0,
        load_seconds=10.0,
        page_seconds=2.0,
        version="3b",
        local_tag="deepseek-ocr:3b",
        local_model_id="deepseek-ocr:3b",
    ),
}

# The in-process PaddleOCR backend.  It is the fallback only on devices that do
# not route OCR through V-Scheduler: the GPU image ships paddlepaddle without a
# working CPU kernel, so selecting it there aborts the worker process.
BUNDLED_MODEL = ModelMeta(
    id="pp-ocrv4",
    name="PP-OCRv4",
    native="",
    prompt="",
    role="fallback",
    capabilities=frozenset({"printed"}),
    vram_gb=0.0,
    load_seconds=0.0,
    page_seconds=1.2,
    version="v4",
)

# Compatibility view for the managed node router.
MODELS: dict[str, tuple[str, str, str]] = {
    key: (meta.name, meta.native, meta.prompt) for key, meta in CATALOG.items()
}
