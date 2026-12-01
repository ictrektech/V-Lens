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

EXPOSE 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

FROM backend AS app
COPY --from=backend /root/.paddleocr /opt/paddleocr-models
COPY --from=web /web/dist /app/static

# GPU profile (amd-cuda): vLLM server with the PaddleOCR-VL vision-language
# model baked in (ModelScope), mirroring the reference deployment on the
# build host. Heavy image — built and shipped only for the amd-cuda profile.
FROM vllm/vllm-openai:v0.18.1-cu130 AS ocr-vllm
RUN pip install --no-cache-dir modelscope \
    && modelscope download --model PaddlePaddle/PaddleOCR-VL-1.5 \
       --local_dir /models/PaddleOCR-VL-1.5 \
    && test -f /models/PaddleOCR-VL-1.5/model.safetensors
ENV MODEL_DIR=/models/PaddleOCR-VL-1.5 \
    SERVED_MODEL_NAME=PaddleOCR-VL-1.5
ENV INVOICE_ENV_FILE=/data/.env \
    DEBUG=false \
    VOS_MODE=false
VOLUME ["/data", "/root/.paddleocr"]
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18080/api/health', timeout=4)"
