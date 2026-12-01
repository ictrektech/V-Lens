# syntax=docker/dockerfile:1

FROM --platform=$BUILDPLATFORM node:20-alpine AS web
WORKDIR /web
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ .
# Local/standalone builds keep the root base path. The VOS package passes the
# app sub-path so assets and API calls resolve under /app/com.ictrek.invoice-manager/.
ARG VITE_BASE_PATH=/
ENV VITE_BASE_PATH=$VITE_BASE_PATH
RUN npm run build

FROM python:3.11-slim-bookworm AS backend
WORKDIR /app

# Install system dependencies for PaddleOCR with retry
RUN for i in 1 2 3 4 5; do \
    apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
        libglib2.0-0 \
        libgl1 \
        libsm6 \
        libxext6 \
        libxrender1 \
    && rm -rf /var/lib/apt/lists/* \
    && break; \
    if [ "$i" -eq 5 ]; then exit 1; fi; \
    sleep 15; \
    done

# Install Python dependencies in a single pass so pip resolves all constraints together.
# rapid-layout/rapid-table ship their ONNX models in the wheels; install them
# without dependencies so they reuse opencv-python-headless and numpy<2.
COPY backend/requirements.txt .
COPY packages/invoice-core /packages/invoice-core
RUN pip install --no-cache-dir -r requirements.txt /packages/invoice-core \
    && pip install --no-cache-dir --no-deps rapid-layout==0.3.0 rapid-table==0.3.0

# Bake the PaddleOCR inference weights into the image so OCR works offline:
# no runtime download, no dependency on platform OCR services. Plain python
# download+extract (no curl in slim images, no paddle engine — instantiating
# PaddleOCR here segfaults under buildx/QEMU). Layout mirrors paddleocr
# 2.7.3's ~/.paddleocr/whl/<task>/<lang>/<model>/.
RUN python - <<'PY'
import os, tarfile, urllib.request

JOBS = [
    ("https://paddleocr.bj.bcebos.com/PP-OCRv4/chinese/ch_PP-OCRv4_det_infer.tar",
     "/root/.paddleocr/whl/det/ch"),
    ("https://paddleocr.bj.bcebos.com/PP-OCRv4/chinese/ch_PP-OCRv4_rec_infer.tar",
     "/root/.paddleocr/whl/rec/ch"),
    ("https://paddleocr.bj.bcebos.com/dygraph_v2.0/ch/ch_ppocr_mobile_v2.0_cls_infer.tar",
     "/root/.paddleocr/whl/cls"),
]
for url, target in JOBS:
    tmp = "/tmp/" + url.rsplit("/", 1)[-1]
    print("downloading", url)
    urllib.request.urlretrieve(url, tmp)
    with tarfile.open(tmp) as tar:
        tar.extractall(target)

expected = [
    "/root/.paddleocr/whl/det/ch/ch_PP-OCRv4_det_infer/inference.pdmodel",
    "/root/.paddleocr/whl/rec/ch/ch_PP-OCRv4_rec_infer/inference.pdmodel",
    "/root/.paddleocr/whl/cls/ch_ppocr_mobile_v2.0_cls_infer/inference.pdmodel",
]
missing = [p for p in expected if not os.path.isfile(p)]
assert not missing, f"missing baked PaddleOCR weights: {missing}"
print("PaddleOCR weights baked:", ", ".join(expected))
PY

# Copy backend application
COPY backend/ .
# The ocr-vllm entrypoint ships in the GPU stage below; it is also copied here
# so the backend test suite covers it inside the CI image.
COPY docker/ocr_vllm_entrypoint.py /app/docker/ocr_vllm_entrypoint.py

EXPOSE 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

FROM backend AS app
COPY --from=backend /root/.paddleocr /opt/paddleocr-models
COPY --from=web /web/dist /app/static

# GPU profile (amd-cuda): vLLM server for the PaddleOCR-VL vision-language
# model. Weights are NOT baked — the compose mounts the platform model hub
# (export/ms/PaddlePaddle/PaddleOCR-VL-1.5), the same convention Image Studio
# uses, so this stage stays a thin alias of the upstream vLLM runtime.
FROM vllm/vllm-openai:v0.18.1-cu130 AS ocr-vllm
ENV INVOICE_ENV_FILE=/data/.env \
    DEBUG=false \
    VOS_MODE=false
VOLUME ["/data", "/root/.paddleocr"]
# The entrypoint pulls the weights from the model hub when the shared mount is
# still empty, waits for them, then execs `vllm serve` itself — so the compose
# service passes no static vLLM arguments.
COPY docker/ocr_vllm_entrypoint.py /app/ocr_vllm_entrypoint.py
ENTRYPOINT ["python3", "/app/ocr_vllm_entrypoint.py"]
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
