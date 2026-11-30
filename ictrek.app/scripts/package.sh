#!/usr/bin/env bash
# Build the pull-mode VOS package: dist/v_lens_<version>_pull.tar
#
# The package contains only app.tar.gz. Image references are derived from the
# release version, so no external release spreadsheet is consulted:
#   <image repo>:amd_v<version>  and  <image repo>:arm_v<version>
#
# Usage: package.sh [--version <version>]
# Env:   PACKAGE_VERSION   version override (CI passes the tag version)
#        V_LENS_IMAGE_REPO override the default registry repository
set -euo pipefail

APP_NAME="v_lens"
APP_ID="com.ictrek.v-lens"
BASE_PATH="/app/com.ictrek.v-lens"
ROUTER_PAGE_ID="v-lens"
ROUTER_HASH_PATH="#/app/app-drawer/${APP_ID}/${ROUTER_PAGE_ID}"
IMAGE_REPO="${V_LENS_IMAGE_REPO:-swr.cn-southwest-2.myhuaweicloud.com/ictrek/v-lens}"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="${ROOT_DIR}/src"
DIST_DIR="${ROOT_DIR}/dist"
STAGE_DIR="${DIST_DIR}/staging"
PACKAGE_ROOT="${DIST_DIR}/package-root"
VERSION_FILE="${ROOT_DIR}/VERSION"
PACKAGE_VERSION="${PACKAGE_VERSION:-}"

die() { echo "package.sh: $*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) PACKAGE_VERSION="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

if [[ -n "${PACKAGE_VERSION}" ]]; then
  version="${PACKAGE_VERSION}"
else
  [[ -f "${VERSION_FILE}" ]] || die "missing VERSION file"
  version="$(tr -d '[:space:]' < "${VERSION_FILE}")"
fi
[[ "${version}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] \
  || die "invalid version: ${version}"

amd_image="${IMAGE_REPO}:amd_v${version}"
arm_image="${IMAGE_REPO}:arm_v${version}"

for d in "${STAGE_DIR}" "${PACKAGE_ROOT}"; do
  [[ -d "${d}" ]] && find "${d}" -mindepth 1 -delete
done
mkdir -p "${STAGE_DIR}" "${PACKAGE_ROOT}"

printf 'V_LENS_AMD_IMAGE=%s\nV_LENS_ARM_IMAGE=%s\n' "${amd_image}" "${arm_image}" > "${STAGE_DIR}/.env"

render_text() {
  python3 - "$1" "$2" "${version}" <<'PY'
import sys
from pathlib import Path
src, dst, version = sys.argv[1], sys.argv[2], sys.argv[3]
Path(dst).write_text(
    Path(src).read_text(encoding="utf-8").replace("__APP_VERSION__", version),
    encoding="utf-8",
)
PY
}

render_compose() {
  python3 - "$1" "$2" "${version}" "${STAGE_DIR}/.env" <<'PY'
import re
import sys
from pathlib import Path

src, dst, version, env_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
env = {}
for line in Path(env_path).read_text(encoding="utf-8").splitlines():
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    env[key] = value

text = Path(src).read_text(encoding="utf-8").replace("__APP_VERSION__", version)

def replace_image(match):
    key = match.group(1)
    if key.endswith("_IMAGE") and key in env:
        return env[key]
    return match.group(0)

text = re.sub(r"\$\{([A-Z0-9_]+)(?::-[^}]*)?\}", replace_image, text)
Path(dst).write_text(text, encoding="utf-8")
PY
}

for f in manifest.yml configs.yml routers.yml README.zh-CN.md README.en.md; do
  [[ -f "${SRC_DIR}/${f}" ]] || die "missing source file: src/${f}"
  render_text "${SRC_DIR}/${f}" "${STAGE_DIR}/${f}"
done
render_compose "${SRC_DIR}/docker-compose.yml" "${STAGE_DIR}/docker-compose.yml"

cp "${SRC_DIR}/icon.png" "${STAGE_DIR}/icon.png"
cp -R "${SRC_DIR}/v-lens" "${STAGE_DIR}/v-lens"
chmod +x "${STAGE_DIR}/v-lens/entrypoint.sh"

# --- verify the rendered package -------------------------------------------
text_files=(
  "${STAGE_DIR}/manifest.yml"
  "${STAGE_DIR}/configs.yml"
  "${STAGE_DIR}/routers.yml"
  "${STAGE_DIR}/docker-compose.yml"
  "${STAGE_DIR}/README.zh-CN.md"
  "${STAGE_DIR}/README.en.md"
  "${STAGE_DIR}/.env"
)
for f in "${text_files[@]}"; do
  if grep -qE '__[A-Z0-9_]+__' "$f"; then
    die "unrendered placeholder in ${f#"${STAGE_DIR}/"}"
  fi
done

grep -qx "version: ${version}" "${STAGE_DIR}/manifest.yml" || die "manifest version mismatch"
grep -qx "  - name: amd-cpu" "${STAGE_DIR}/manifest.yml" || die "manifest is missing the amd-cpu profile"
grep -qx "  - name: arm-cpu" "${STAGE_DIR}/manifest.yml" || die "manifest is missing the arm-cpu profile"
grep -qx "require-profiles: true" "${STAGE_DIR}/manifest.yml" || die "manifest must require a profile"
grep -qx "  basePath: ${BASE_PATH}" "${STAGE_DIR}/manifest.yml" || die "unexpected frontend.basePath"
grep -qx '^oauth2:' "${STAGE_DIR}/manifest.yml" || die "manifest must declare the VOS OAuth2 client"
grep -qx "id: ${APP_ID}" "${STAGE_DIR}/manifest.yml" || die "manifest app id mismatch"

for image in "${amd_image}" "${arm_image}"; do
  grep -qFx "    image: ${image}" "${STAGE_DIR}/docker-compose.yml" \
    || die "compose image mismatch: expected ${image}"
done
if grep -qE '\$\{[A-Z0-9_]*_IMAGE\}' "${STAGE_DIR}/docker-compose.yml"; then
  die "unresolved image variable in docker-compose.yml"
fi
grep -q 'VOS_MODE: "true"' "${STAGE_DIR}/docker-compose.yml" || die "compose must set VOS_MODE=true"
grep -qF 'HeaderRegexp(`Sec-Fetch-Dest`, `document`)' "${STAGE_DIR}/docker-compose.yml" \
  || die "compose must redirect top-level document opens to the VOS hash route"
grep -qF "${ROUTER_HASH_PATH}" "${STAGE_DIR}/docker-compose.yml" \
  || die "compose redirect must target ${ROUTER_HASH_PATH}"
grep -q 'external: true' "${STAGE_DIR}/docker-compose.yml" || die "compose must join the external vos_default network"

grep -qE "^[[:space:]]*- id: ${ROUTER_PAGE_ID}$" "${STAGE_DIR}/routers.yml" \
  || die "routers.yml must declare page id ${ROUTER_PAGE_ID}"
grep -qF "iframe-src: ${BASE_PATH}/?v=${version}" "${STAGE_DIR}/routers.yml" \
  || die "routers.yml iframe-src mismatch"
if grep -qE 'iframe-src:[[:space:]]*https?://' "${STAGE_DIR}/routers.yml"; then
  die "routers.yml iframe-src must be a same-origin /app path"
fi
grep -q 'entry-point:[[:space:]]*true' "${STAGE_DIR}/routers.yml" || die "routers.yml needs entry-point: true"
grep -q 'embed:[[:space:]]*true' "${STAGE_DIR}/routers.yml" || die "routers.yml needs embed: true"

head -c 8 "${STAGE_DIR}/icon.png" | grep -q $'\x89PNG' || die "icon.png is not a PNG"
[[ -x "${STAGE_DIR}/v-lens/entrypoint.sh" ]] || die "entrypoint.sh is not executable"

# --- assemble the package ---------------------------------------------------
tar czf "${DIST_DIR}/app.tar.gz" -C "${STAGE_DIR}" \
  .env manifest.yml docker-compose.yml configs.yml routers.yml icon.png \
  README.zh-CN.md README.en.md v-lens
cp "${DIST_DIR}/app.tar.gz" "${PACKAGE_ROOT}/app.tar.gz"

package="${DIST_DIR}/${APP_NAME}_${version}_pull.tar"
tar cf "${package}" -C "${PACKAGE_ROOT}" app.tar.gz
[[ "$(tar tf "${package}" | wc -l | tr -d ' ')" == "1" ]] || die "outer tar must hold only app.tar.gz"

echo "package.sh: built ${package}"
echo "package.sh: amd image ${amd_image}"
echo "package.sh: arm image ${arm_image}"
