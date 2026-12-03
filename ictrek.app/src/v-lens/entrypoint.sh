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

if [ -n "${V_SCHEDULER_BACKEND_CONFIG_B64:-}" ] || [ "${V_LENS_MODE:-normal}" = "worker" ]; then
  echo "v-lens: deploy the dedicated v-lens-ocr-worker image for node OCR" >&2
  exit 64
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
