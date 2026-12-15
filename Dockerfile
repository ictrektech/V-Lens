# No syntax directive needed: Docker 27's builtin frontend (v1.7) supports
# heredocs natively, so the build does not pull docker/dockerfile from a registry.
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

# Install system dependencies for OpenCV / rapid-* with retry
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

# Copy backend application
COPY backend/ .

EXPOSE 18080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

FROM backend AS app
COPY --from=web /web/dist /app/static

COPY ictrek.app/src/v-lens/entrypoint.sh /etc/v-lens/entrypoint.sh
RUN chmod +x /etc/v-lens/entrypoint.sh
CMD ["/bin/sh", "/etc/v-lens/entrypoint.sh"]
