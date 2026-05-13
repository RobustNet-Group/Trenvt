#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
HOST_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
DOCKERFILE_PATH="${SCRIPT_DIR}/Dockerfile"

IMAGE_NAME="claude-sandbox:latest"
CONTAINER_NAME="claude-sandbox"

build() {
  docker build -t "${IMAGE_NAME}" -f "${DOCKERFILE_PATH}" "${SCRIPT_DIR}"
}

run() {
  docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
  docker run -dit \
    --name "${CONTAINER_NAME}" \
    --gpus all \
    --shm-size=64g \
    --privileged \
    --cap-add=ALL \
    --security-opt seccomp=unconfined \
    --security-opt apparmor=unconfined \
    -v /lib/modules:/lib/modules:ro \
    -v "${HOST_DIR}:/workspace:rw" \
    -w /workspace \
    "${IMAGE_NAME}"
  echo "Container started: ${CONTAINER_NAME}"
}

attach() {
  local user="${1:-ubuntu}"
  if [[ "${user}" == "root" ]]; then
    docker exec -it -u root -w /workspace "${CONTAINER_NAME}" /bin/bash
  else
    docker exec -it -u ubuntu -w /workspace "${CONTAINER_NAME}" /bin/bash -lc \
      "source /home/ubuntu/.venv/bin/activate && exec /bin/bash"
  fi
}

case "${1:-all}" in
  build)  build ;;
  run)    run ;;
  attach) attach "${2:-ubuntu}" ;;
  all)    build && run ;;
  *)      echo "Usage: $0 {build|run|attach [root]|all}" ;;
esac
