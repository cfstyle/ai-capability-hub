#!/usr/bin/env bash
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail

mode="full"
app_archive="${2:-}"
if (( $# > 2 )) || { (( $# > 0 )) && [[ "$1" != "app" && "$1" != "code" && "$1" != "packages" ]]; }; then
    echo "Usage: bash install.sh [code|app|packages [archive.tar.gz]]" >&2
    exit 2
fi
if [[ "${1:-}" == "app" || "${1:-}" == "code" || "${1:-}" == "packages" ]]; then
    mode="$1"
    if [[ -n "$app_archive" && "$app_archive" != /* ]]; then
        app_archive="$PWD/$app_archive"
    fi
fi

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

extract_compose_host_port() {
    awk '
        /^[[:space:]]*ports:[[:space:]]*$/ { in_ports=1; next }
        in_ports && /^[[:space:]]*-[[:space:]]*/ {
            line = $0
            sub(/^[[:space:]]*-[[:space:]]*/, "", line)
            gsub(/["\047[:space:]]/, "", line)
            sub(/\/(tcp|udp)$/, "", line)
            if (line ~ /:8080$/) {
                sub(/:8080$/, "", line)
                if (line ~ /^\$\{HUB_PORT:-[0-9]+\}$/) {
                    sub(/^\$\{HUB_PORT:-/, "", line)
                    sub(/\}$/, "", line)
                } else {
                    n = split(line, parts, ":")
                    line = parts[n]
                }
                if (line ~ /^[1-9][0-9]{0,4}$/ && (line + 0) <= 65535) {
                    print line
                    exit
                }
            }
            next
        }
        in_ports && !/^[[:space:]]*(#|$)/ { in_ports=0 }
    ' docker-compose.yml
}

persist_hub_port_to_env() {
    local target_port="$1"
    local temp_env
    temp_env="$(mktemp .env.XXXXXX)"
    if [[ -e .env ]]; then
        cp -p -- .env "$temp_env"
    fi
    awk -v port="$target_port" '
        /^[[:space:]]*(export[[:space:]]+)?HUB_PORT[[:space:]]*=/ {
            if (!written++) print "HUB_PORT=" port
            next
        }
        { print }
        END { if (!written) print "HUB_PORT=" port }
    ' .env > "$temp_env"
    mv -f -- "$temp_env" .env
}

env_hub_port="$(read_env_var HUB_PORT)"
hub_port="${HUB_PORT:-$env_hub_port}"
if [[ -z "$env_hub_port" && -f docker-compose.yml ]]; then
    compose_host_port="$(extract_compose_host_port || true)"
    if [[ -n "$compose_host_port" && "$compose_host_port" != "8080" ]]; then
        persist_hub_port_to_env "$compose_host_port"
        echo "[ACH] 检测到宿主机现有自定义端口 $compose_host_port，已自动写入 .env (HUB_PORT=$compose_host_port)"
        if [[ -z "$hub_port" ]]; then
            hub_port="$compose_host_port"
        fi
    fi
fi
hub_port="${hub_port:-8080}"
if [[ ! "$hub_port" =~ ^[1-9][0-9]{0,4}$ ]] || (( hub_port > 65535 )); then
    echo "错误: HUB_PORT 必须为 1~65535 的合法 TCP 端口，当前值: $hub_port" >&2
    exit 1
fi
export HUB_PORT="$hub_port"

docker network inspect rgone-shared-net >/dev/null 2>&1 || docker network create rgone-shared-net

backup_hub_db() {
    local stamp="$1"
    if [[ ! -f data/hub.db ]]; then
        return 0
    fi
    local db_backup="data/hub.db.bak.${stamp}"
    while [[ -e "$db_backup" ]]; do
        db_backup="data/hub.db.bak.${stamp}.$$"
    done
    local py_bin=""
    if python3 -c 'import sqlite3' >/dev/null 2>&1; then
        py_bin="python3"
    elif python -c 'import sqlite3' >/dev/null 2>&1; then
        py_bin="python"
    fi
    if [[ -n "$py_bin" ]]; then
        "$py_bin" - data/hub.db "$db_backup" <<'PY'
import os, sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
tmp_path = f"{dst_path}.tmp"
src = sqlite3.connect(src_path, timeout=10.0)
dst = sqlite3.connect(tmp_path)
try:
    with dst:
        src.backup(dst)
finally:
    dst.close()
    src.close()
os.replace(tmp_path, dst_path)
PY
    elif command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 data/hub.db ".backup '$db_backup'"
    else
        cp -- data/hub.db "$db_backup"
        touch -- "$db_backup" 2>/dev/null || true
    fi
    echo "[ACH] 已备份数据库: data/hub.db -> $db_backup"

    local keep_count="${HUB_DB_BACKUP_KEEP:-10}"
    if [[ ! "$keep_count" =~ ^[0-9]+$ ]]; then
        echo "[ACH] 警告: HUB_DB_BACKUP_KEEP=${keep_count} 非法，已回退为默认值 10" >&2
        keep_count=10
    fi
    if (( keep_count > 0 )); then
        if [[ -n "$py_bin" ]]; then
            "$py_bin" - "$keep_count" "$db_backup" <<'PY'
import glob, os, sys

keep = int(sys.argv[1])
current = os.path.abspath(sys.argv[2])
candidates = [
    os.path.abspath(p)
    for p in glob.glob("data/hub.db.bak.*")
    if os.path.isfile(p) and not p.endswith(".tmp")
]
candidates.sort(key=lambda p: (os.path.getmtime(p), p), reverse=True)
to_delete = [p for p in candidates[keep:] if p != current]
removed = 0
for p in to_delete:
    try:
        os.remove(p)
        removed += 1
    except OSError as exc:
        print(f"[ACH] 警告: 清理旧备份失败 ({p}): {exc}", file=sys.stderr)
if removed > 0:
    print(f"[ACH] 已清理旧数据库备份 {removed} 份（保留最近 {keep} 份）")
PY
        else
            local removed=0
            local idx=0
            local f=""
            while IFS= read -r f; do
                [[ -z "$f" || "$f" == *.tmp || ! -f "$f" ]] && continue
                idx=$((idx + 1))
                if (( idx > keep_count )) && [[ "$f" != "$db_backup" ]]; then
                    rm -f -- "$f" && removed=$((removed + 1))
                fi
            done < <(ls -1t data/hub.db.bak.* 2>/dev/null || true)
            if (( removed > 0 )); then
                echo "[ACH] 已清理旧数据库备份 ${removed} 份（保留最近 ${keep_count} 份）"
            fi
        fi
    fi
}

sync_dir_clean() {
    local src_dir="$1"
    local dst_dir="$2"
    if [[ ! -d "$src_dir" ]]; then
        return 0
    fi
    mkdir -p -- "$dst_dir"
    rm -rf -- "${dst_dir:?}"/* "${dst_dir:?}"/.[!.]* "${dst_dir:?}"/..?* 2>/dev/null || true
    cp -a -- "$src_dir"/. "$dst_dir"/
}

install_offline_packages() {
    local pkg_root="$1"
    local req_file="$pkg_root/extra-requirements.txt"
    local wheels_src="$pkg_root/wheels"

    if [[ ! -f "$req_file" || ! -s "$req_file" ]]; then
        return 0
    fi
    if [[ ! -d "$wheels_src" ]]; then
        echo "错误: 检测到 extra-requirements.txt 但缺少 wheels 目录 ($wheels_src)" >&2
        exit 1
    fi

    mkdir -p -- "$ROOT_DIR/data/wheels" "$ROOT_DIR/data/shared-packages"
    sync_dir_clean "$wheels_src" "$ROOT_DIR/data/wheels"
    cp -- "$req_file" "$ROOT_DIR/data/wheels/extra-requirements.txt"

    local runner_img=""
    if docker image inspect mcp-runner:latest >/dev/null 2>&1; then
        runner_img="mcp-runner:latest"
    elif docker image inspect ai-capability-hub-hub-core:latest >/dev/null 2>&1; then
        runner_img="ai-capability-hub-hub-core:latest"
    else
        echo "错误: 离线安装增量依赖需要本地已加载 mcp-runner:latest 或 ai-capability-hub-hub-core:latest" >&2
        exit 1
    fi

    echo "[ACH] 使用 $runner_img 离线安装增量 Python 依赖到 ./data/shared-packages..."
    docker run --rm \
        -v "$ROOT_DIR/data/wheels:/wheels:ro" \
        -v "$ROOT_DIR/data/shared-packages:/shared-packages" \
        "$runner_img" \
        pip install --no-index --find-links=/wheels --target=/shared-packages --upgrade -r /wheels/extra-requirements.txt
}

if [[ "$mode" == "app" || "$mode" == "code" || "$mode" == "packages" ]]; then
    if [[ "$mode" == "code" ]]; then
        if ! docker image inspect ai-capability-hub-hub-core:latest >/dev/null 2>&1; then
            echo "错误: code 模式要求本地已存在基础镜像 ai-capability-hub-hub-core:latest，请先执行一次 app 或全量安装。" >&2
            exit 1
        fi
        if [[ -z "$app_archive" ]]; then
            for candidate in \
                "$ROOT_DIR/ach-code.tar.gz" \
                "$ROOT_DIR/build/ach-code.tar.gz" \
                "$ROOT_DIR/../ach-code.tar.gz"; do
                if [[ -f "$candidate" ]]; then
                    app_archive="$candidate"
                    break
                fi
            done
        fi
    elif [[ "$mode" == "packages" ]]; then
        if [[ -z "$app_archive" ]]; then
            architecture="$(docker info --format '{{.Architecture}}')"
            case "$architecture" in
                x86_64|amd64) architecture=amd64 ;;
                aarch64|arm64) architecture=arm64 ;;
                *)
                    printf '错误: 不支持的 Docker 架构: %s\n' "$architecture" >&2
                    exit 1
                    ;;
            esac
            for candidate in \
                "$ROOT_DIR/ach-packages-${architecture}.tar.gz" \
                "$ROOT_DIR/build/ach-packages-${architecture}.tar.gz" \
                "$ROOT_DIR/../ach-packages-${architecture}.tar.gz"; do
                if [[ -f "$candidate" ]]; then
                    app_archive="$candidate"
                    break
                fi
            done
        fi
    elif [[ -z "$app_archive" ]]; then
        architecture="$(docker info --format '{{.Architecture}}')"
        case "$architecture" in
            x86_64|amd64) architecture=amd64 ;;
            aarch64|arm64) architecture=arm64 ;;
            *)
                printf '错误: 不支持的 Docker 架构: %s\n' "$architecture" >&2
                exit 1
                ;;
        esac
        for candidate in \
            "$ROOT_DIR/ach-app-${architecture}.tar.gz" \
            "$ROOT_DIR/build/ach-app-${architecture}.tar.gz" \
            "$ROOT_DIR/../ach-app-${architecture}.tar.gz"; do
            if [[ -f "$candidate" ]]; then
                app_archive="$candidate"
                break
            fi
        done
    fi
    if [[ -z "$app_archive" || ! -f "$app_archive" ]]; then
        printf '错误: 未找到增量升级包: %s\n' "${app_archive:-ach-${mode}.tar.gz}" >&2
        exit 1
    fi

    stage="$(mktemp -d "$ROOT_DIR/.ach-app.XXXXXX")"
    trap 'if [[ "${stage%/*}" == "$ROOT_DIR" && "${stage##*/}" == .ach-app.* ]]; then rm -rf -- "$stage"; fi' EXIT
    tar --no-same-owner -xzf "$app_archive" -C "$stage"
    if [[ "$mode" == "code" ]]; then
        pkg_dir="$stage/ach-code"
    elif [[ "$mode" == "packages" ]]; then
        pkg_dir="$stage/ach-packages"
    else
        pkg_dir="$stage/ach-app"
    fi
    if [[ ! -d "$pkg_dir" ]]; then
        sums_found="$(find "$stage" -maxdepth 2 -name SHA256SUMS -print -quit)"
        if [[ -z "$sums_found" ]]; then
            echo "错误: 增量包 $app_archive 结构无效（缺少 SHA256SUMS）" >&2
            exit 1
        fi
        pkg_dir="$(dirname -- "$sums_found")"
    fi
    if [[ -f "$pkg_dir/SHA256SUMS" ]]; then
        echo "[ACH] 校验增量包完整性 (SHA256SUMS)..."
        (cd -- "$pkg_dir" && sha256sum -c SHA256SUMS)
    fi
    if [[ "${ACH_INSTALL_SELF_UPDATED:-0}" != "1" && -f "$pkg_dir/install.sh" ]] &&
        ! cmp -s "$pkg_dir/install.sh" "$ROOT_DIR/install.sh"; then
        echo "[ACH] 检测到新版 install.sh，自动更新并接力执行升级..."
        cp -- "$pkg_dir/install.sh" "$ROOT_DIR/install.sh"
        chmod +x "$ROOT_DIR/install.sh"
        rm -rf -- "$stage"
        trap - EXIT
        ACH_INSTALL_SELF_UPDATED=1 exec bash "$ROOT_DIR/install.sh" "$mode" "$app_archive"
    fi

    if [[ "$mode" == "app" ]]; then
        if [[ ! -f "$pkg_dir/image.tar" ]]; then
            echo "错误: 增量包中缺少 image.tar" >&2
            exit 1
        fi
        echo "[ACH] 导入增量镜像 $pkg_dir/image.tar..."
        docker load -i "$pkg_dir/image.tar"
    elif [[ "$mode" == "packages" ]]; then
        echo "[ACH] 增量依赖包模式 (packages)：准备安装离线 Python 依赖..."
    else
        echo "[ACH] 纯代码增量模式 (code)：跳过 Docker 镜像导入..."
    fi

    upgrade_stamp="$(date +%Y%m%d_%H%M%S)"
    for compose_file in docker-compose.yml docker-compose.prod.yml; do
        if [[ -f "$pkg_dir/$compose_file" ]]; then
            if [[ -f "$compose_file" ]] && ! cmp -s "$compose_file" "$pkg_dir/$compose_file"; then
                backup_file="${compose_file}.bak.${upgrade_stamp}"
                while [[ -e "$backup_file" ]]; do
                    backup_file="${compose_file}.bak.${upgrade_stamp}.$$"
                done
                cp -p -- "$compose_file" "$backup_file"
                echo "[ACH] 已备份旧配置: $compose_file -> $backup_file"
            fi
            cp -- "$pkg_dir/$compose_file" "$compose_file"
        fi
    done

    mkdir -p -- data logs data/shared-packages data/wheels services
    if [[ -d "$pkg_dir/services" ]]; then
        echo "[ACH] 同步官方内置服务到 ./services/（保留自定义插件与 ./data/）..."
        for item in "$pkg_dir/services"/* "$pkg_dir/services"/.[!.]* "$pkg_dir/services"/..?*; do
            [[ -e "$item" ]] || continue
            name="${item##*/}"
            if [[ -d "$item" ]]; then
                rm -rf -- "services/$name"
                cp -a -- "$item" "services/$name"
            else
                cp -a -- "$item" "services/$name"
            fi
        done
    fi

    if [[ -d "$pkg_dir/hub-core/src" ]]; then
        echo "[ACH] 同步核心代码到 ./hub-core/src/..."
        sync_dir_clean "$pkg_dir/hub-core/src" "hub-core/src"
    fi
    if [[ -d "$pkg_dir/docs" ]]; then
        echo "[ACH] 同步文档到 ./docs/..."
        sync_dir_clean "$pkg_dir/docs" "docs"
    fi

    install_offline_packages "$pkg_dir"

    if [[ ! -f hub-core/src/main.py ]]; then
        echo "错误: 宿主机 ./hub-core/src/main.py 不存在，中止启动以防空目录挂载覆盖容器 /app/src" >&2
        exit 1
    fi

    echo "[ACH] 停止 hub-core 并备份 SQLite 数据库..."
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml stop hub-core || true
    backup_hub_db "$upgrade_stamp"

    echo "[ACH] 校验 Compose 配置并重建拉起 hub-core (HUB_PORT=$hub_port)..."
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml config --quiet
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build --force-recreate hub-core
else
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
                pkg_root="$(dirname -- "$img_tar")"
                if [[ -d "$pkg_root/hub-core/src" ]]; then
                    sync_dir_clean "$pkg_root/hub-core/src" "hub-core/src"
                fi
                if [[ -d "$pkg_root/docs" ]]; then
                    sync_dir_clean "$pkg_root/docs" "docs"
                fi
                install_offline_packages "$pkg_root"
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
    if [[ -f "$ROOT_DIR/extra-requirements.txt" && -d "$ROOT_DIR/wheels" ]]; then
        install_offline_packages "$ROOT_DIR"
    fi

    if [[ ! -f hub-core/src/main.py ]]; then
        echo "错误: 宿主机 ./hub-core/src/main.py 不存在，中止启动以防空目录挂载覆盖容器 /app/src" >&2
        exit 1
    fi

    echo "[ACH] 校验 Compose 配置并离线拉起服务..."
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml config --quiet
    "${compose[@]}" -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build
fi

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

echo "[ACH] 部署成功: $health_url -> HTTP 200 (HUB_PORT=$hub_port)"
