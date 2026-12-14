#!/usr/bin/env bash
set -euo pipefail

# 构建共享 Python 底座 mcp-runner:latest 与各应用镜像
# 用法:
#   ./scripts/build.sh
#   APT_MIRROR=http://mirrors.tencent.com PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple NPM_REGISTRY=https://registry.npmmirror.com ./scripts/build.sh

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

python3 -c '
import importlib.util, re, sys
spec = importlib.util.spec_from_file_location("demo_pack", "services/python-mcp-demo/pack.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
base = {re.sub(r"[-_.]+", "-", re.split(r"[\s\[<>=!~@;]", l.split(" #", 1)[0].strip(), 1)[0]).lower()
        for l in open("services/runner/requirements.txt", encoding="utf-8") if l.strip() and not l.strip().startswith(("#", "-"))}
assert base == set(mod.RUNNER_BASE_PACKAGES), f"RUNNER_BASE_PACKAGES 与 services/runner/requirements.txt 不一致: diff={base ^ set(mod.RUNNER_BASE_PACKAGES)}"
'

APT_MIRROR="${APT_MIRROR:-}"
PIP_INDEX_URL="${PIP_INDEX_URL:-}"
NPM_REGISTRY="${NPM_REGISTRY:-}"

echo "[1/2] Building shared Python base image: mcp-runner:latest ..."
docker build \
  ${APT_MIRROR:+--build-arg APT_MIRROR="$APT_MIRROR"} \
  ${PIP_INDEX_URL:+--build-arg PIP_INDEX_URL="$PIP_INDEX_URL"} \
  -t mcp-runner:latest \
  ./services/runner

echo "[2/2] Building docker-compose services (hub-core shares mcp-runner:latest) ..."
docker-compose build \
  ${APT_MIRROR:+--build-arg APT_MIRROR="$APT_MIRROR"} \
  ${PIP_INDEX_URL:+--build-arg PIP_INDEX_URL="$PIP_INDEX_URL"} \
  ${NPM_REGISTRY:+--build-arg NPM_REGISTRY="$NPM_REGISTRY"}

echo "Build complete."
