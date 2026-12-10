#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail

usage() {
    echo "Usage: bash scripts/export-offline.sh [code [--with-packages]|app|packages|all] [linux/amd64|linux/arm64]"
}

mode="all"
platform="linux/amd64"
with_packages=0

while (( $# > 0 )); do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        code|app|packages|all)
            mode="$1"
            shift
            ;;
        --with-packages)
            with_packages=1
            shift
            ;;
        linux/amd64|linux/arm64)
            platform="$1"
            shift
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
done

if (( with_packages == 1 )) && [[ "$mode" != "code" ]]; then
    echo "错误: --with-packages 仅支持与 code 模式组合使用" >&2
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

find_python_bin() {
    if command -v python3 >/dev/null 2>&1; then
        echo "python3"
    elif command -v python >/dev/null 2>&1; then
        echo "python"
    else
        echo "错误: 未找到 python3 或 python，无法解析增量依赖" >&2
        return 1
    fi
}

download_extra_wheels() {
    local target_dir="$1"
    local target_platform="$2"
    local py_bin
    py_bin="$(find_python_bin)"

    mkdir -p -- "$target_dir/wheels"
    "$py_bin" "$ROOT_DIR/scripts/collect_extra_requirements.py" \
        --runner-req "$ROOT_DIR/services/runner/requirements.txt" \
        --services-dir "$ROOT_DIR/services" \
        --output "$target_dir/extra-requirements.txt"

    if [[ ! -s "$target_dir/extra-requirements.txt" ]]; then
        echo "[ACH] 未检测到超出 mcp-runner 底座的增量 Python 依赖，跳过 wheel 下载。"
        return 0
    fi

    if ! docker image inspect "$RUNNER_IMAGE" >/dev/null 2>&1; then
        echo "错误: 增量依赖下载需要本地已存在底座镜像 $RUNNER_IMAGE，请先加载或运行 bash scripts/export-offline.sh all $target_platform" >&2
        exit 1
    fi

    echo "[ACH] 使用 $RUNNER_IMAGE ($target_platform) 下载底座外增量依赖 wheels..."
    docker run --rm --platform "$target_platform" \
        -e PIP_INDEX_URL="${PIP_INDEX_URL:-}" \
        -v "$target_dir:/out" \
        "$RUNNER_IMAGE" \
        sh -c 'mkdir -p /out/wheels && if [ -n "${PIP_INDEX_URL:-}" ]; then pip download -i "$PIP_INDEX_URL" -d /out/wheels -r /out/extra-requirements.txt; else pip download -d /out/wheels -r /out/extra-requirements.txt; fi'
}

if [[ "$mode" == "packages" ]]; then
    archive_root="ach-packages"
    pkg_dir="$stage/$archive_root"
    mkdir -p -- "$pkg_dir"
    echo "[ACH] Staging offline Python extra packages bundle ($platform)..."
    download_extra_wheels "$pkg_dir" "$platform"
    cp -- scripts/install.sh "$pkg_dir/install.sh"
    chmod +x "$pkg_dir/install.sh"
    filename="ach-packages-${arch}.tar.gz"
elif [[ "$mode" == "code" ]]; then
    archive_root="ach-code"
    pkg_dir="$stage/$archive_root"
    mkdir -p -- "$pkg_dir"
    if (( with_packages == 1 )); then
        echo "[ACH] Staging code + extra packages incremental bundle ($platform)..."
        download_extra_wheels "$pkg_dir" "$platform"
    else
        echo "[ACH] Staging pure-code incremental bundle (no docker build/image export)..."
    fi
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

        echo "[3/4] Exporting images, extra wheels and staging clean offline bundle..."
        docker image save -o "$pkg_dir/images.tar" "$RUNNER_IMAGE" "$HUB_CORE_IMAGE"
        download_extra_wheels "$pkg_dir" "$platform"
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

if [[ "$mode" != "packages" ]]; then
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
fi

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

if [[ "$mode" == "code" ]] && (( with_packages == 0 )); then
    py_bin="$(find_python_bin || true)"
    if [[ -n "$py_bin" ]]; then
        extra_list="$("$py_bin" "$ROOT_DIR/scripts/collect_extra_requirements.py" --runner-req "$ROOT_DIR/services/runner/requirements.txt" --services-dir "$ROOT_DIR/services" 2>/dev/null || true)"
        if [[ -n "$extra_list" ]]; then
            echo ""
            echo "[ACH] 提示: 检测到服务存在超出 mcp-runner 底座的增量依赖:"
            echo "$extra_list" | sed 's/^/  - /'
            echo "[ACH] 若目标环境尚未安装上述依赖，请运行以下任一命令打包:"
            echo "      bash scripts/export-offline.sh packages $platform"
            echo "      bash scripts/export-offline.sh code --with-packages $platform"
        fi
    fi
fi
