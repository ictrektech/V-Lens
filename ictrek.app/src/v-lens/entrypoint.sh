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

if [ -n "${V_SCHEDULER_BACKEND_CONFIG_B64:-}" ] || [ "${V_LENS_MODE:-normal}" = "worker" ]; then
  echo "v-lens: worker mode is no longer supported; OCR runs on V-Scheduler managed Ollama" >&2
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
# /data holds plaintext secrets (/data/.env, /data/.ocr-endpoint-key). The
# container runs as root, so this makes the host-side bind target root-only.
chmod 700 "${storage}" 2>/dev/null || true
for secret_file in "${storage}/.env" "${storage}/.ocr-endpoint-key"; do
  if [ -f "${secret_file}" ]; then
    chmod 600 "${secret_file}" 2>/dev/null || true
  fi
done
export INVOICE_ENV_FILE="${INVOICE_ENV_FILE:-${storage}/.env}"

echo "v-lens: VOS_MODE=true, storage=${storage}, env=${INVOICE_ENV_FILE}"
exec uvicorn app.main:app --host 0.0.0.0 --port 18080
