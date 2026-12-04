#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail

usage() {
    echo "Usage: bash scripts/export-offline.sh [code|app|all] [linux/amd64|linux/arm64]"
}

mode="all"
platform="linux/amd64"
if (( $# == 1 )); then
    case "$1" in
        -h|--help) usage; exit 0 ;;
        code|app|all) mode="$1" ;;
        linux/amd64|linux/arm64) platform="$1" ;;
        *) usage >&2; exit 2 ;;
    esac
elif (( $# == 2 )); then
    case "$1" in
        app|all) mode="$1" ;;
        *) usage >&2; exit 2 ;;
    esac
    case "$2" in
        linux/amd64|linux/arm64) platform="$2" ;;
        *) usage >&2; exit 2 ;;
    esac
elif (( $# > 2 )); then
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

if [[ "$mode" == "code" ]]; then
    archive_root="ach-code"
    pkg_dir="$stage/$archive_root"
    mkdir -p -- "$pkg_dir"
    echo "[ACH] Staging pure-code incremental bundle (no docker build/image export)..."
    cp -- docker-compose.yml docker-compose.prod.yml "$pkg_dir/"
    filename="ach-code.tar.gz"
else
    if [[ "$mode" == "all" ]]; then
        echo "[1/4] Building $RUNNER_IMAGE ($platform)..."
        if docker buildx version >/dev/null 2>&1; then
            docker buildx build --platform "$platform" --load \
                "${runner_args[@]}" -t "$RUNNER_IMAGE" ./services/runner
        else
            DOCKER_BUILDKIT=0 docker build \
                "${runner_args[@]}" -t "$RUNNER_IMAGE" ./services/runner
        fi
    else
        echo "[1/3] Skipping base image $RUNNER_IMAGE build (app incremental mode)..."
        if ! docker image inspect "$RUNNER_IMAGE" >/dev/null 2>&1; then
            echo "错误: 增量模式要求本地已存在底座镜像 $RUNNER_IMAGE，请先运行一次全量打包 bash scripts/export-offline.sh all $platform" >&2
            exit 1
        fi
    fi

    if [[ "$mode" == "all" ]]; then
        echo "[2/4] Building $HUB_CORE_IMAGE ($platform)..."
    else
        echo "[2/3] Building $HUB_CORE_IMAGE ($platform)..."
    fi
    if docker buildx version >/dev/null 2>&1; then
        docker buildx build --platform "$platform" --load \
            --build-arg "BASE_IMAGE=$RUNNER_IMAGE" \
            -f hub-core/Dockerfile -t "$HUB_CORE_IMAGE" .
    else
        DOCKER_BUILDKIT=0 docker build \
            --build-arg "BASE_IMAGE=$RUNNER_IMAGE" \
            -f hub-core/Dockerfile -t "$HUB_CORE_IMAGE" .
    fi

    if [[ "$mode" == "all" ]]; then
        archive_root="ai-capability-hub"
        pkg_dir="$stage/$archive_root"
        mkdir -p -- "$pkg_dir"

        echo "[3/4] Exporting images and staging clean offline bundle..."
        docker image save -o "$pkg_dir/images.tar" "$RUNNER_IMAGE" "$HUB_CORE_IMAGE"
        cp -- docker-compose.yml docker-compose.prod.yml .env.example "$pkg_dir/"
        filename="ach-offline-${arch}.tar.gz"
    else
        archive_root="ach-app"
        pkg_dir="$stage/$archive_root"
        mkdir -p -- "$pkg_dir"

        echo "[3/3] Exporting hub-core image and staging incremental app bundle..."
        docker image save -o "$pkg_dir/image.tar" "$HUB_CORE_IMAGE"
        cp -- docker-compose.yml docker-compose.prod.yml "$pkg_dir/"
        filename="ach-app-${arch}.tar.gz"
    fi
fi

cp -- scripts/install.sh "$pkg_dir/install.sh"
chmod +x "$pkg_dir/install.sh"

mkdir -p -- "$pkg_dir/services" "$pkg_dir/hub-core/src" "$pkg_dir/docs"
tar -C services \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='tests' \
    --exclude='runner' \
    --exclude='*.pyc' \
    --exclude='*.log' \
    --exclude='.pid' \
    -cf - . | tar -C "$pkg_dir/services" -xf -

tar -C hub-core/src \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -cf - . | tar -C "$pkg_dir/hub-core/src" -xf -

tar -C docs \
    --exclude='archive' \
    -cf - . | tar -C "$pkg_dir/docs" -xf -

(
    cd -- "$pkg_dir"
    find . -type f ! -name SHA256SUMS | sed 's|^\./||' | LC_ALL=C sort | tr '\n' '\0' | xargs -0 sha256sum -- > SHA256SUMS
)

if [[ "$mode" == "all" ]]; then
    echo "[4/4] Creating build/$filename..."
else
    echo "[ACH] Creating build/$filename..."
fi
tar -czf "$stage/$filename" -C "$stage" "$archive_root"
mv -f -- "$stage/$filename" "$build_dir/$filename"
(
    cd -- "$build_dir"
    sha256sum -- "$filename" > "${filename}.sha256"
)

echo "Created build/$filename and build/${filename}.sha256"
