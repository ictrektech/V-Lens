# syntax=docker/dockerfile:1

# The OCR worker target uses the published Ollama runtime for the target device.
ARG OLLAMA_IMAGE=ollama/ollama:latest
FROM ${OLLAMA_IMAGE} AS ocr-worker
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/ocr-venv
COPY backend/requirements-ocr-worker.txt /app/requirements-ocr-worker.txt
RUN /opt/ocr-venv/bin/pip install --no-cache-dir -r requirements-ocr-worker.txt
COPY backend/app/config.py backend/app/worker.py /app/app/
COPY backend/app/services/ocr_model_provision.py backend/app/services/provider_presets.py /app/app/services/
COPY backend/app/services/weight_transfers.py /app/app/services/
COPY ictrek.app/src/v-lens/ocr-worker.sh /etc/v-lens/ocr-worker.sh
ENV PATH=/opt/ocr-venv/bin:$PATH OLLAMA_MODELS=/data/ollama/models OCR_MODEL_CACHE_ROOT=/data/v-lens-models
EXPOSE 18080
ENTRYPOINT ["/bin/bash", "/etc/v-lens/ocr-worker.sh"]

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

COPY ictrek.app/src/v-lens/entrypoint.sh /etc/v-lens/entrypoint.sh
RUN chmod +x /etc/v-lens/entrypoint.sh
CMD ["/bin/sh", "/etc/v-lens/entrypoint.sh"]
