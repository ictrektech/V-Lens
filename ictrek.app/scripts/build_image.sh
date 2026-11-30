#!/usr/bin/env bash
# Build and push one single-architecture image for a VOS release.
#
# Run this on a matching native build host: --target amd on x86_64, --target arm
# on aarch64. CI does the same thing through buildx/QEMU; this script is for
# local and offline builds.
#
# Usage: build_image.sh --target amd|arm --version <version> [--no-push]
# Env:   V_LENS_IMAGE_REPO  override the default registry repository
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
app_dir="$(cd "${script_dir}/.." && pwd)"
repo_root="$(cd "${app_dir}/.." && pwd)"

IMAGE_REPO="${V_LENS_IMAGE_REPO:-swr.cn-southwest-2.myhuaweicloud.com/ictrek/v-lens}"
BASE_PATH="$(tr -d '[:space:]' < "${app_dir}/src/v-lens/base-path")"

target=""
version=""
no_push=0

die() { echo "build_image.sh: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target) target="${2:-}"; shift 2 ;;
    --version) version="${2:-}"; shift 2 ;;
    --no-push) no_push=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "${target}:$(uname -m)" in
  amd:x86_64|amd:amd64) platform=amd64 ;;
  arm:aarch64|arm:arm64) platform=arm64 ;;
  *) die "select --target amd or arm on a matching native build host" ;;
esac

[[ "${version}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] \
  || die "pass --version as a bare semver, e.g. 0.1.1"

image_tag="${target}_v${version//-/_}"
image="${IMAGE_REPO}:${image_tag}"
(( no_push )) && image="v-lens:${image_tag}"

echo "build_image.sh: target=${target} platform=linux/${platform} image=${image}"
cd "${repo_root}"
docker buildx build \
  --platform "linux/${platform}" \
  --target app \
  --load \
  --provenance=false \
  --sbom=false \
  --build-arg "VITE_BASE_PATH=${BASE_PATH}/" \
  --tag "${image}" \
  .

actual="$(docker image inspect "${image}" --format '{{.Architecture}}')"
[[ "${actual}" == "${platform}" ]] || die "built ${actual}, expected ${platform}"
docker run --rm --entrypoint python "${image}" -c 'import app.main' \
  || die "image cannot import the FastAPI app"

if (( no_push )); then
  echo "build_image.sh: built ${image} (not pushed)"
  exit 0
fi

docker push "${image}"
docker manifest inspect "${image}" >/dev/null
echo "build_image.sh: pushed ${image}"
