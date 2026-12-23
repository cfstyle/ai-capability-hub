# AI Capability Hub

> 企业级 AI 业务能力中心 — MCP 聚合网关

[![Version](https://img.shields.io/badge/version-0.2.2-blue.svg)]()
[![Status](https://img.shields.io/badge/status-生产就绪-success.svg)]()

## 简介

AI Capability Hub 是面向企业的 AI 业务能力聚合平台。它基于 [Model Context Protocol (MCP)](https://modelcontextprotocol.io) 标准，将分散在各业务系统中的能力统一暴露为标准化的 MCP Tools，供 AI Agent / Copilot 直接调用。

**核心价值：** 让 AI 不再需要逐个对接业务系统，只需连接一个 Hub 即可获得所有已注册的业务能力。

## 架构概览

```
┌───────────────────────┐
│   AI Agent / Copilot  │
│   (MCP Client)        │
└──────────┬────────────┘
           │ MCP (Streamable HTTP)
           ▼
┌───────────────────────┐
│   Hub Core (网关)      │
│   ┌─────────────────┐ │
│   │ MCP 聚合代理     │ │  ← 对外：统一 MCP Server
│   │ (FastMCP Proxy)  │ │  ← 对内：多下游 MCP Client
│   ├─────────────────┤ │
│   │ 服务注册表       │ │  ← 管理下游服务注册
│   ├─────────────────┤ │
│   │ 治理层           │ │  ← 风险分级、审批、审计
│   ├─────────────────┤ │
│   │ REST 管理 API    │ │  ← 运维管理接口
│   └─────────────────┘ │
└──────────┬────────────┘
           │ MCP (Streamable HTTP)
     ┌─────┴──────────────┬────────────────┐
     ▼                    ▼                ▼
┌──────────┐        ┌───────────┐    ┌───────────┐
│ 数据查询  │        │ 金融/制度  │    │ 协同通知   │
│ daas/db  │        │ ticm/policy│    │ xiaomishu │
└──────────┘        └───────────┘    └───────────┘
```

## 快速开始

### 方式一：本地命令行直接开发调试（推荐）

激活你本地配置好的 `py311` conda 环境：

```bash
conda activate py311
```

**1. 启动任意内置业务 MCP 服务（以 `xiaomishu` / `echarts-viz` 为例）：**
```bash
python services/xiaomishu/server.py
```
> 健康检查：访问 `http://127.0.0.1:8090/healthz` 验证是否正常（所有内置业务服务均托管于 `services/` 下，也可由 `hub-core` 进程管理器自动拉起）。

**2. 启动 Hub Core 聚合网关（端口 8080）：**
```bash
cd hub-core
uvicorn src.main:app --host 127.0.0.1 --port 8080 --reload
```
> 健康检查：访问 `http://127.0.0.1:8080/healthz`

**3. 运行单元测试：**
```bash
cd hub-core && pytest tests -q
```

---

### 方式二：Docker Compose 容器部署（生产发布/隔离验证）

所有 Python 服务（`hub-core` 及 `services/` 下业务 MCP）统一共享 `mcp-runner:latest` 底座镜像，构建时请使用 `scripts/build.sh`：

```bash
# 1. 复制环境变量配置
cp .env.example .env

# 2. 构建共享 Python 底座及各服务镜像
./scripts/build.sh

# （国内网络可使用镜像源参数加速构建）
# APT_MIRROR=http://mirrors.tencent.com \
# PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple \
# NPM_REGISTRY=https://registry.npmmirror.com \
# ./scripts/build.sh

# 3. 启动所有服务
docker-compose up -d

# 4. 检查服务状态与健康检查
docker-compose ps
curl http://localhost:8080/healthz
```

如需增量同步至隔离内网环境（前端已合并至 `RgOne/frontend`），请使用 `bash scripts/export-offline.sh code`（纯代码 `< 300KB`）、`bash scripts/export-offline.sh code --with-packages`（代码 + 新增 Python 依赖）或 `bash scripts/export-offline.sh all linux/amd64`（首次全量，含 `mcp-runner:latest` 与 `ai-capability-hub-hub-core:latest`）。详见 [升级手册](docs/UPGRADE_GUIDE.md)。

## 项目结构

```
ai-capability-hub/
├── hub-core/                  # Hub Core 聚合网关
│   ├── src/
│   │   ├── api/               # REST 管理 API
│   │   ├── gateway/           # MCP 聚合代理
│   │   ├── governance/        # 治理层（风险分级、审批）
│   │   ├── registry/          # 服务注册表
│   │   ├── config.py          # 配置加载
│   │   └── main.py            # 应用入口
│   ├── tests/                 # 测试
│   ├── Dockerfile
│   └── requirements.txt
├── services/                  # 官方内置业务 MCP 服务（均基于 FastMCP + mcp-runner）
│   ├── builtin-services.json  # 10 大内置服务清单（xiaomishu/echarts-viz/db-query/daas-query/daas-hr/daas-biz/rgone-portal/ruyicha/ticm-query/policy-query）
│   ├── python-mcp-demo/       # 标准插件脚手架与红线规范
│   └── <service-id>/          # 各业务服务（server.py + manifest.json + QUICKSTART.md + tests/）
├── scripts/                   # 底座构建、离线增量导出与安装脚本
├── docs/                      # 面向人员阅读的方案、规范与升级文档
├── PROJECT_MEMORY.md          # 面向 AI 与维护者的紧凑模块地图与发布红线
├── docker-compose.yml         # 生产编排
├── docker-compose.dev.yml     # 开发覆盖
├── .env.example               # 环境变量模板
└── README.md
```

## 开发指南

### 本地开发环境

**Hub Core（Python）：**

```bash
cd hub-core
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn src.main:app --host 0.0.0.0 --port 8080 --reload
```

**业务 MCP 服务本地调试：**

```bash
cd services/xiaomishu
pip install -r requirements.txt
python server.py
```

### 运行测试

```bash
cd hub-core
pytest tests/ -v
```

## 内置业务 MCP 服务概览

平台在 `services/builtin-services.json` 中内置了 10 个开箱即用的业务 MCP 服务，统一运行在 `mcp-runner:latest` 共享底座上，支持进程托管、热插拔与权限分级（L0/L1/L2）：

- 数据分析与查询：`db-query`、`daas-query`、`daas-hr`、`daas-biz`、`echarts-viz`
- 金融、尽调与制度：`ticm-query`、`ruyicha`、`policy-query`
- 协同与办公通知：`xiaomishu`、`rgone-portal`

## 当前状态

**版本：** V0.2.2+ — 生产协同阶段

- [x] Hub Core 聚合网关与治理中间件（L0/L1/L2 权限、个人凭据隔离与脱敏审计）
- [x] 10 个官方内置业务 MCP 服务上线与标准化门禁
- [x] 与 RgOne 统一门户、90 天免登、个人工作台与增量升级流程联调通过

## 相关文档

- [AI 协作记忆与工程红线（维护者 / AI 速查）](PROJECT_MEMORY.md)
- [MCP 插件开发与发布规范](docs/MCP插件开发与发布规范.md)
- [离线部署与增量升级手册](docs/UPGRADE_GUIDE.md)
- [ADR-010：自研业务 MCP 服务交付架构与共享底座](docs/adr/ADR-010-业务MCP交付架构与共享底座.md)
- [总体方案](docs/企业级%20AI%20业务能力中心-总体方案.md)

## License

Private — Internal Use Only

## 官方内置 MCP 服务

Compose 默认启用 `HUB_AUTO_SYNC_BUILTIN_SERVICES=true`。本地直接运行 Python 时默认关闭。设置 `HUB_BUILTIN_SERVICES` 可在 `services/builtin-services.json` 中筛选启用项，例如 `echarts-viz`。管理员可以带管理凭据调用 `POST /api/v1/services/sync-builtin` 重试。管理员停用的服务会继续保持停用，已保存的运行变量和工具策略会保留。

小秘书默认以模拟模式运行。切换到真实推送前，在服务运行配置中设置 `XIAOMISHU_PUSH_URL`，关闭 `MOCK_MODE` 并重启该服务。

需要手动热发布时，执行 `python scripts/package-mcp.py --builtin` 或 `python scripts/package-mcp.py echarts-viz`，将 `dist/` 中的 ZIP 上传到 RgOne 的 MCP 服务治理页面。

新装或升级后，设置 `ACH_URL` 和已有的 `HUB_ADMIN_API_KEY`，再核验 `services/builtin-services.json` 中启用的 10 个内置服务是否全部托管上线。未启用管理密钥的环境可使用 RgOne 管理员 JWT，并将请求头替换为 `Authorization: Bearer ...`。

```sh
curl -fsS -H "X-Admin-Key: ${HUB_ADMIN_API_KEY}" "${ACH_URL%/}/api/v1/services" |
python -c 'import json,sys; expected={x["service_id"] for x in json.load(open("services/builtin-services.json", encoding="utf-8"))["services"] if x.get("enabled")}; services={s["id"]:s for s in json.load(sys.stdin)}; missing=[sid for sid in sorted(expected) if sid not in services or services[sid]["status"]!="active" or services[sid]["runtime_mode"]!="managed_process"]; assert not missing, f"Inactive builtin services: {missing}"; print(f"All {len(expected)} builtin MCP services active")'
```
