"""OCR models served by V-Scheduler's managed Ollama runtime."""

MODELS = {
    "paddleocr-vl-1.6": (
        "PaddleOCR-VL 1.6", "hf.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF:latest", "OCR:",
    ),
    "glm-ocr": ("GLM-OCR", "glm-ocr:q8_0", "Text Recognition:"),
    "deepseek-ocr": ("DeepSeek-OCR", "deepseek-ocr:3b", "Free OCR."),
}
