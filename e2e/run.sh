#!/usr/bin/env bash
# Build (if needed) and run the isolated `step23-plugins-e2e:latest` container
# against the current checkout of 23step-plugins.
#
# Uses `docker create` + `docker cp` + `docker start -a` (no host bind mounts)
# so it works identically on macOS, Linux, and Docker-in-Docker CI runners with
# zero state leakage between runs.
#
# Usage:
#   ./e2e/run.sh                      # Run all 5 harness E2E tests (+ live if STEP23_MCP_KEY is set)
#   ./e2e/run.sh --build              # Force rebuild of step23-plugins-e2e:latest, then run all
#   ./e2e/run.sh claude               # Run a single target: all|claude|codex|cursor|gemini|antigravity|live
#   STEP23_MCP_KEY=st_... ./e2e/run.sh live
set -euo pipefail

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "${HERE}/.." && pwd)
IMAGE="${STEP23_PLUGINS_E2E_IMAGE:-step23-plugins-e2e:latest}"

FORCE_BUILD=0
TARGET="${STEP23_E2E_TARGET:-all}"

while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --build)
      FORCE_BUILD=1
      shift
      ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *)
      TARGET="$1"
      shift
      ;;
  esac
done

if [[ "${FORCE_BUILD}" == "1" ]] || ! docker image inspect "${IMAGE}" >/dev/null 2>&1; then
  echo "=== Building isolated plugins E2E image (${IMAGE}) ==="
  docker build -f "${HERE}/Dockerfile" -t "${IMAGE}" "${HERE}"
fi

ENV_FILE=$(mktemp)
chmod 600 "${ENV_FILE}"
CID=""

cleanup() {
  rm -f "${ENV_FILE}"
  if [[ -n "${CID}" ]]; then
    docker rm -f "${CID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

{
  printf 'STEP23_E2E_TARGET=%s\n' "${TARGET}"
  for var in \
    STEP23_MCP_KEY \
    STEP23_MCP_URL \
    ANTHROPIC_API_KEY \
    OPENAI_API_KEY \
    CURSOR_API_KEY \
    GEMINI_API_KEY
  do
    val="${!var:-}"
    if [[ -n "${val}" ]]; then
      printf '%s=%s\n' "${var}" "${val}"
    fi
  done
} > "${ENV_FILE}"

CONTAINER_NAME="step23-plugins-e2e-${TARGET}-$$"
CID=$(docker create \
  --name "${CONTAINER_NAME}" \
  --init \
  --add-host=host.docker.internal:host-gateway \
  --env-file "${ENV_FILE}" \
  "${IMAGE}" \
  bash -lc '
    set -euo pipefail
    sudo chown -R runner:runner /workspace
    cd /workspace
    python3 /workspace/e2e/test_plugins_e2e.py
  ')

rm -f "${ENV_FILE}"

TAR_EXTRA=(--no-xattrs)
if tar --version 2>/dev/null | grep -qi bsdtar; then
  TAR_EXTRA+=(--no-mac-metadata)
fi

COPYFILE_DISABLE=1 tar "${TAR_EXTRA[@]}" -C "${REPO_ROOT}" \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  -cf - . | docker cp - "${CID}:/workspace"

echo "=== Starting ephemeral E2E container ${CONTAINER_NAME} (target=${TARGET}) ==="
docker start -a "${CID}"
