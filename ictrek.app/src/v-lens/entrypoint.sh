#!/bin/sh
# VOS app entrypoint.
#
# VOS_MODE is the single deployment switch:
#   VOS_MODE=false (default) — standalone / local mode. Behaves exactly like the
#     image CMD, so `docker run` and the repo's local compose files are unaffected.
#   VOS_MODE=true — VOS mode. Persist runtime config under VOS app storage and
#     start the single server process.
#
# Keep this script dependency-free: it runs before anything else in the image.
set -eu

# The compose file mounts /root/.paddleocr as a volume, which shadows whatever
# the image holds there. Seed the persisted volume from the bundled weights on
# first run so OCR works offline from the very first request.
if [ -d /opt/paddleocr-models/whl ] && [ ! -d /root/.paddleocr/whl ]; then
  mkdir -p /root/.paddleocr
  cp -r /opt/paddleocr-models/. /root/.paddleocr/
  echo "v-lens: seeded bundled PaddleOCR weights"
fi

# V-Scheduler backend deployments inject this config blob. The image is then a
# worker, even if the deployment payload cannot pass extra environment vars.
if [ -n "${V_SCHEDULER_BACKEND_CONFIG_B64:-}" ]; then
  V_LENS_MODE=worker
fi

# Worker mode: the same image runs only the OCR surface. ollama is bundled in
# the GPU image and stays on loopback; the worker proxies /v1 to it.
if [ "${V_LENS_MODE:-normal}" = "worker" ]; then
  export OCR_OLLAMA_API_URL="${OCR_OLLAMA_API_URL:-http://127.0.0.1:11434}"
  # ollama stores 1.9 GB of weights. /data is the persistent volume the
  # scheduler gives every backend deployment; /root would lose them on restart.
  if [ -d /data ]; then
    export OLLAMA_MODELS="${OLLAMA_MODELS:-/data/ollama}"
    mkdir -p "${OLLAMA_MODELS}"
  fi
  if command -v ollama >/dev/null 2>&1; then
    echo "v-lens: worker mode, starting ollama on 127.0.0.1:11434"
    OLLAMA_HOST=127.0.0.1:11434 ollama serve &
  else
    echo "v-lens: worker mode, ollama not found; /health will report model unavailable"
  fi
  exec uvicorn app.worker:app --host 0.0.0.0 --port 18080
fi

if [ "${VOS_MODE:-false}" != "true" ]; then
  echo "v-lens: VOS_MODE=${VOS_MODE:-false}, starting standalone server"
  exec uvicorn app.main:app --host 0.0.0.0 --port 18080
fi

# VOS_APP_STORAGE_PATH is a host path; compose mounts its data/ subdirectory at
# /data, so the container-side storage root is always /data.
storage="/data"
mkdir -p "${storage}"
export INVOICE_ENV_FILE="${INVOICE_ENV_FILE:-${storage}/.env}"

echo "v-lens: VOS_MODE=true, storage=${storage}, env=${INVOICE_ENV_FILE}"
exec uvicorn app.main:app --host 0.0.0.0 --port 18080
