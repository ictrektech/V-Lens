#!/usr/bin/env bash
# Build a local image (no push, no Feishu) and swap it into the running VOS
# deployment on this machine, so code changes can be eyeballed without going
# through the release flow.
#
# Usage: dev_swap.sh [--skip-build] [--container NAME]
#   Builds ictrek.app/scripts/build_image.sh --no-push --no-feishu (native
#   arch, tag arm_YYYYMMDD / amd_YYYYMMDD), then force-recreates the VOS app
#   service with --pull never so the freshly built local image is used.
#
# The compose project / service / image ref are read from the target
# container's own compose labels, so the swap always lands on the exact
# deployment you point at.
#
# Rollback: the previous image ID is printed and saved to
# .last_swap_previous_image.txt. Restore with:
#   docker tag <old-id> <image-ref> && rerun this script --skip-build
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKIP_BUILD=0
CONTAINER="${V_LENS_SWAP_CONTAINER:-vos-app-com-ictrek-v-lens-01m8tby3aymcpwxk77pt31a15d-app-arm-cuda-1}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-build) SKIP_BUILD=1; shift ;;
    --container) CONTAINER="${2:-}"; shift 2 ;;
    *) echo "[ERROR] unknown argument: $1" >&2; exit 1 ;;
  esac
done

label() { docker inspect "${CONTAINER}" --format "{{index .Config.Labels \"${1}\"}}"; }

[[ -n "$(docker inspect "${CONTAINER}" --format '{{.Id}}' 2>/dev/null)" ]] \
  || { echo "[ERROR] container not found: ${CONTAINER}" >&2; exit 1; }

PROJECT="$(label com.docker.compose.project)"
SERVICE="$(label com.docker.compose.service)"
COMPOSE_FILES="$(label com.docker.compose.project.config_files)"
WORKING_DIR="$(label com.docker.compose.project.working_dir)"
IMAGE_REF="$(docker inspect "${CONTAINER}" --format '{{.Config.Image}}')"

compose() {
  local files=()
  IFS=',' read -r -a files <<< "${COMPOSE_FILES}"
  local args=()
  for f in "${files[@]}"; do args+=(-f "${f}"); done
  docker compose "${args[@]}" -p "${PROJECT}" --project-directory "${WORKING_DIR}" "$@"
}

echo "[INFO] target:  ${CONTAINER}"
echo "[INFO] project: ${PROJECT} / service: ${SERVICE}"
echo "[INFO] image:   ${IMAGE_REF}"

if [[ "${SKIP_BUILD}" != "1" ]]; then
  "${repo_root}/ictrek.app/scripts/build_image.sh" --no-push --no-feishu
fi

old_id="$(docker inspect "${CONTAINER}" --format '{{.Image}}')"
echo "[INFO] previous image id (rollback): ${old_id}"
echo "${old_id}" > "${repo_root}/.last_swap_previous_image.txt"

echo "[INFO] force-recreating service ${SERVICE} (pull never -> uses local build)"
compose up -d --force-recreate --pull never "${SERVICE}"

# The app service has no compose healthcheck; poll the in-container health
# endpoint instead. Port 18080 per Dockerfile EXPOSE (override if needed).
APP_PORT="${V_LENS_SWAP_APP_PORT:-18080}"
echo "[INFO] waiting for /api/health on ${APP_PORT}..."
ok=0
for _ in $(seq 1 60); do
  code="$(docker exec "${CONTAINER}" python3 -c \
    "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:${APP_PORT}/api/health',timeout=5).status)" \
    2>/dev/null || echo 000)"
  if [[ "${code}" == "200" ]]; then
    echo "[OK] /api/health = 200"
    ok=1
    break
  fi
  sleep 5
done
[[ "${ok}" == "1" ]] || {
  echo "[ERROR] health check timeout; recent logs:" >&2
  docker logs --tail 30 "${CONTAINER}" >&2
  exit 1
}

docker ps --filter "name=${CONTAINER}" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
echo "[INFO] swapped. Rollback id saved in .last_swap_previous_image.txt"
