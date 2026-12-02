#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ -f "$SCRIPT_DIR/docker-compose.yml" ]]; then
    ROOT_DIR="$SCRIPT_DIR"
else
    ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
fi
cd -- "$ROOT_DIR"

docker info --format '{{.ServerVersion}}' >/dev/null
compose=(docker compose)
if ! "${compose[@]}" version >/dev/null 2>&1; then
    compose=(docker-compose)
    "${compose[@]}" version >/dev/null
fi

if [[ ! -f .env ]]; then
    echo "错误: 未找到 $ROOT_DIR/.env，请先执行 cp .env.example .env 并填写生产必填项。" >&2
    exit 1
fi

read_env_var() {
    local key="$1"
    awk -v k="$key" '
        /^[[:space:]]*(#|$)/ { next }
        {
            line = $0
            sub(/\r$/, "", line)
            sub(/^[[:space:]]*(export[[:space:]]+)?/, "", line)
            idx = index(line, "=")
            if (idx == 0) next
            name = substr(line, 1, idx - 1)
            gsub(/[[:space:]]+$/, "", name)
            if (name != k) next
            val = substr(line, idx + 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
            if ((val ~ /^".*"$/) || (val ~ /^\047.*\047$/)) {
                val = substr(val, 2, length(val) - 2)
            } else {
                sub(/[[:space:]]+#.*/, "", val)
                gsub(/[[:space:]]+$/, "", val)
            }
            found = val
        }
        END { printf "%s", found }
    ' .env
}

required_vars=(
    HUB_RGONE_JWT_SECRET
    HUB_MCP_JWT_SECRET
    HUB_INTERNAL_SERVICE_SECRET
    HUB_CREDENTIAL_ENCRYPTION_KEY
    HUB_PUBLIC_MCP_URL
)

missing_vars=()
for var_name in "${required_vars[@]}"; do
    var_val="$(read_env_var "$var_name")"
    if [[ -z "$var_val" ]]; then
        missing_vars+=("$var_name")
    fi
done

if (( ${#missing_vars[@]} > 0 )); then
    printf '错误: .env 缺少生产必填项或值为空: %s\n' "${missing_vars[*]}" >&2
    exit 1
fi

rgone_jwt_secret="$(read_env_var HUB_RGONE_JWT_SECRET)"
mcp_jwt_secret="$(read_env_var HUB_MCP_JWT_SECRET)"
if [[ "$mcp_jwt_secret" == "$rgone_jwt_secret" ]]; then
    echo "错误: HUB_MCP_JWT_SECRET 严禁与 HUB_RGONE_JWT_SECRET 相同，请独立生成。" >&2
    exit 1
fi

for forbidden in "hub-dev-secret-change-me" "super_secret_jwt_key_for_rgone_portal_2026" "change-me"; do
    if [[ "$rgone_jwt_secret" == "$forbidden" || "$mcp_jwt_secret" == "$forbidden" ]]; then
        echo "错误: 生产环境禁止使用默认占位 JWT 密钥，请在 .env 中替换为高强度随机值。" >&2
        exit 1
    fi
done

hub_port="${HUB_PORT:-$(read_env_var HUB_PORT)}"
hub_port="${hub_port:-8080}"
if [[ ! "$hub_port" =~ ^[1-9][0-9]{0,4}$ ]] || (( hub_port > 65535 )); then
    echo "错误: HUB_PORT 必须为 1~65535 的合法 TCP 端口，当前值: $hub_port" >&2
    exit 1
fi

if ! docker network inspect rgone-net >/dev/null 2>&1; then
    echo "错误: Docker 共享网络 rgone-net 不存在，请先在 RgOne 目录运行 sh install.sh。" >&2
    exit 1
fi

if [[ -f images.tar ]]; then
    if [[ -f SHA256SUMS ]]; then
        echo "[ACH] 校验离线包完整性 (SHA256SUMS)..."
        sha256sum -c SHA256SUMS
    fi
    echo "[ACH] 导入离线镜像 images.tar..."
    docker load -i images.tar
else
    offline_archive=""
    for candidate in \
        "$ROOT_DIR/ach-offline-amd64.tar.gz" \
        "$ROOT_DIR/ach-offline-arm64.tar.gz" \
        "$ROOT_DIR/build/ach-offline-amd64.tar.gz" \
        "$ROOT_DIR/build/ach-offline-arm64.tar.gz"; do
        if [[ -f "$candidate" ]]; then
            offline_archive="$candidate"
            break
        fi
    done

    if [[ -n "$offline_archive" ]]; then
        if tar -tzf "$offline_archive" 2>/dev/null | grep -Eq '(^|/)images\.tar$'; then
            stage="$(mktemp -d "$ROOT_DIR/.ach-load.XXXXXX")"
            trap 'rm -rf -- "$stage"' EXIT
            tar --no-same-owner -xzf "$offline_archive" -C "$stage"
            img_tar="$(find "$stage" -maxdepth 2 -name images.tar -print -quit)"
            if [[ -z "$img_tar" ]]; then
                echo "错误: 离线包 $offline_archive 中未找到 images.tar" >&2
                exit 1
            fi
            echo "[ACH] 从 $offline_archive 导入离线镜像..."
            docker load -i "$img_tar"
            rm -rf -- "$stage"
            trap - EXIT
        else
            echo "[ACH] 导入离线镜像 $offline_archive..."
            docker load -i "$offline_archive"
        fi
    elif ! docker image inspect ai-capability-hub-hub-core:latest >/dev/null 2>&1; then
        echo "错误: 未找到 images.tar 或 ach-offline-*.tar.gz，且本地缺少镜像 ai-capability-hub-hub-core:latest" >&2
        exit 1
    else
        echo "[ACH] 未发现离线镜像包，复用本地已加载镜像 ai-capability-hub-hub-core:latest"
    fi
fi

mkdir -p -- data logs data/shared-packages data/wheels

echo "[ACH] 校验 Compose 配置并离线拉起服务..."
"${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml config --quiet
"${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build

health_url="http://127.0.0.1:${hub_port}/healthz"
echo "[ACH] 等待健康检查就绪: $health_url"
probe_ok=0
for _ in $(seq 1 30); do
    status_code=""
    if command -v curl >/dev/null 2>&1; then
        status_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$health_url" || true)"
    elif command -v python3 >/dev/null 2>&1; then
        status_code="$(python3 -c "import urllib.request; print(urllib.request.urlopen('$health_url', timeout=3).status)" 2>/dev/null || true)"
    elif "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml exec -T hub-core curl -sf http://127.0.0.1:8080/healthz >/dev/null 2>&1; then
        status_code="200"
    fi
    if [[ "$status_code" == "200" ]]; then
        probe_ok=1
        break
    fi
    sleep 2
done

if [[ "$probe_ok" -ne 1 ]]; then
    echo "错误: AI Capability Hub 健康检查未通过 ($health_url 未返回 200)" >&2
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml ps -a >&2 || true
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml logs --no-color --tail 80 hub-core >&2 || true
    exit 1
fi

echo "[ACH] 部署成功: $health_url -> HTTP 200"
