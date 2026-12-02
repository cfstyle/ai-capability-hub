#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail

usage() {
    echo "Usage: bash scripts/export-offline.sh [linux/amd64|linux/arm64]"
}

platform="${1:-linux/amd64}"
case "$platform" in
    -h|--help) usage; exit 0 ;;
    linux/amd64|linux/arm64) ;;
    *) usage >&2; exit 2 ;;
esac
if (( $# > 1 )); then
    usage >&2
    exit 2
fi

arch="${platform#linux/}"
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd -- "$ROOT_DIR"

APT_MIRROR="${APT_MIRROR:-}"
PIP_INDEX_URL="${PIP_INDEX_URL:-}"
RUNNER_IMAGE="mcp-runner:latest"
HUB_CORE_IMAGE="ai-capability-hub-hub-core:latest"

build_dir="$ROOT_DIR/build"
mkdir -p -- "$build_dir"
stage="$(mktemp -d "$build_dir/.ach-export.XXXXXX")"
cleanup() {
    if [[ "$stage" == "$build_dir"/.ach-export.* ]]; then
        rm -rf -- "$stage"
    fi
}
trap cleanup EXIT

runner_args=()
if [[ -n "$APT_MIRROR" ]]; then
    runner_args+=(--build-arg "APT_MIRROR=$APT_MIRROR")
fi
if [[ -n "$PIP_INDEX_URL" ]]; then
    runner_args+=(--build-arg "PIP_INDEX_URL=$PIP_INDEX_URL")
fi

echo "[1/4] Building $RUNNER_IMAGE ($platform)..."
if docker buildx version >/dev/null 2>&1; then
    docker buildx build --platform "$platform" --load \
        "${runner_args[@]}" -t "$RUNNER_IMAGE" ./services/runner
else
    DOCKER_BUILDKIT=0 docker build \
        "${runner_args[@]}" -t "$RUNNER_IMAGE" ./services/runner
fi

echo "[2/4] Building $HUB_CORE_IMAGE ($platform)..."
if docker buildx version >/dev/null 2>&1; then
    docker buildx build --platform "$platform" --load \
        --build-arg "BASE_IMAGE=$RUNNER_IMAGE" \
        -f hub-core/Dockerfile -t "$HUB_CORE_IMAGE" .
else
    DOCKER_BUILDKIT=0 docker build \
        --build-arg "BASE_IMAGE=$RUNNER_IMAGE" \
        -f hub-core/Dockerfile -t "$HUB_CORE_IMAGE" .
fi

archive_root="ai-capability-hub"
pkg_dir="$stage/$archive_root"
mkdir -p -- "$pkg_dir/services"

echo "[3/4] Exporting images and staging clean offline bundle..."
docker image save -o "$pkg_dir/images.tar" "$RUNNER_IMAGE" "$HUB_CORE_IMAGE"

cp -- docker-compose.yml docker-compose.prod.yml .env.example "$pkg_dir/"
cp -- scripts/install.sh "$pkg_dir/install.sh"
chmod +x "$pkg_dir/install.sh"

tar -C services \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='tests' \
    --exclude='runner' \
    --exclude='*.pyc' \
    --exclude='*.log' \
    --exclude='.pid' \
    -cf - . | tar -C "$pkg_dir/services" -xf -

(
    cd -- "$pkg_dir"
    find . -type f ! -name SHA256SUMS | LC_ALL=C sort | sed 's|^\./||' | xargs sha256sum -- > SHA256SUMS
)

filename="ach-offline-${arch}.tar.gz"
echo "[4/4] Creating build/$filename..."
tar -czf "$stage/$filename" -C "$stage" "$archive_root"
mv -f -- "$stage/$filename" "$build_dir/$filename"
(
    cd -- "$build_dir"
    sha256sum -- "$filename" > "${filename}.sha256"
)

echo "Created build/$filename and build/${filename}.sha256"
