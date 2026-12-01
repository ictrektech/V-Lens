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
# no runtime download, no dependency on platform OCR services. Pure curl+tar:
# instantiating the PaddleOCR engine here segfaults under buildx/QEMU.
# Layout mirrors paddleocr 2.7.3's ~/.paddleocr/whl/<task>/<lang>/<model>/.
RUN set -eux; \
    mkdir -p /root/.paddleocr/whl/det/ch /root/.paddleocr/whl/rec/ch /root/.paddleocr/whl/cls; \
    curl -fsSL -o /tmp/det.tar https://paddleocr.bj.bcebos.com/PP-OCRv4/chinese/ch_PP-OCRv4_det_infer.tar \
      && tar -xf /tmp/det.tar -C /root/.paddleocr/whl/det/ch; \
    curl -fsSL -o /tmp/rec.tar https://paddleocr.bj.bcebos.com/PP-OCRv4/chinese/ch_PP-OCRv4_rec_infer.tar \
      && tar -xf /tmp/rec.tar -C /root/.paddleocr/whl/rec/ch; \
    curl -fsSL -o /tmp/cls.tar https://paddleocr.bj.bcebos.com/dygraph_v2.0/ch/ch_ppocr_mobile_v2.0_cls_infer.tar \
      && tar -xf /tmp/cls.tar -C /root/.paddleocr/whl/cls; \
    rm -f /tmp/det.tar /tmp/rec.tar /tmp/cls.tar; \
    test -f /root/.paddleocr/whl/det/ch/ch_PP-OCRv4_det_infer/inference.pdmodel; \
    test -f /root/.paddleocr/whl/rec/ch/ch_PP-OCRv4_rec_infer/inference.pdmodel; \
    test -f /root/.paddleocr/whl/cls/ch_ppocr_mobile_v2.0_cls_infer/inference.pdmodel

# Copy backend application
COPY backend/ .

EXPOSE 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

FROM backend AS app
COPY --from=backend /root/.paddleocr /opt/paddleocr-models
COPY --from=web /web/dist /app/static
ENV INVOICE_ENV_FILE=/data/.env \
    DEBUG=false \
    VOS_MODE=false
VOLUME ["/data", "/root/.paddleocr"]
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18080/api/health', timeout=4)"
