# AI Capability Hub — AI 协作记忆与工程红线 (Project Memory)

> **定位**：本文档面向 AI（Gemini / Antigravity）与维护工程师，用于新窗口快速定位代码、核对跨仓契约和遵守发版红线；面向人的开发、接入与升级指南见 `README.md`、`docs/` 及各服务 `QUICKSTART.md`。  
> **维护原则**：仅在服务清单、跨仓契约、打包/依赖流水线或工程债变化时更新；普通 bugfix 不改本文档。临时执行计划统一放 `.ai-plans/YYYY-MM-DD-<主题>.md`（已加入 `.gitignore`）。

---

## 1. 核心架构与目录地图

| 区域 | 关键路径 | 职责说明 |
| --- | --- | --- |
| **聚合网关核心** | `hub-core/src/` | `main.py`（入口）、`config.py`（配置）、`gateway/`（FastMCP Proxy 聚合代理与 `plugin_manager.py` 子进程托管）、`governance/`（`L0/L1/L2/L3` 风险分级、`hub:audit` 只读审计权限、凭据透传、脱敏审计、`user_question` 采集）、`registry/`（SQLite WAL 注册表 `store.py`）、`api/`（REST 管理接口、`admin_ext.py` 通用管理扩展透传及 `/stats/analytics`、`/stats/users/{id}/summary`、`/stats/tools/...`、`/stats/users-usage` 全景统计接口） |
| **管理端 UI** | **已迁至 `RgOne`** | 纯无头引擎模式；MCP 服务治理、工具审批与审计 UI 全部合并在 `RgOne/frontend/src/views/admin/mcp/`，不再从本仓构建或导出 `hub-admin`（仓库内遗留 `hub-admin/` 目录仅待清理，勿改动） |
| **共享运行底座** | `services/runner/` | `mcp-runner:latest` 通用 Python 底座（约 300MB），**禁止**为单个 Python MCP 另建独立 Dockerfile |
| **打包与运维脚本** | `scripts/` | `build.sh`（先建底座再建服务）、`export-offline.sh`（`code` / `code --with-packages` / `packages` / `all` 离线导出）、`collect_extra_requirements.py`（自动汇总增量依赖）、`install.sh`（内网安装/升级）、`package-mcp.py`（打单服务 ZIP） |
| **脚手架与规范** | `services/python-mcp-demo/`、`docs/MCP插件开发与发布规范.md` | 新建业务 MCP 的标准模板与代码红线（以 `docs/MCP插件开发与发布规范.md` 为唯一权威源） |

### 内置业务 MCP 服务清单（`services/builtin-services.json`，共 10 个）

| service_id | 分类 | 核心职责 / 架构要点 |
| --- | --- | --- |
| `daas-query` | 数据分析 | 科技部通用问数引擎（共享 `engine.py`、`policy.py` 双层脱敏、`rules/*.json` 动态发现） |
| `daas-hr` | 人力资源 | 基于 `../daas-query/` 引擎的 HR 绩效问数薄壳（放行 `bcas.C_/D_/E_`，拦截 `A_/B_`） |
| `daas-biz` | 数据分析 | **业务数据分析助手**（基于 `../daas-query/` 引擎的薄壳：Fail-Closed 表白名单 `business_acl.json` + 行级组织隔离 `row_policy.json` + `sqlglot` AST 防侧信道；**规则路径必须用容器绝对路径 `/app/data/daas-biz-rules/*.json`**） |
| `db-query` | 数据分析 | 通用只读数据库查询 |
| `echarts-viz` | 数据分析 | 确定性编译标准 ECharts JSON（协议 `rgone.echarts.v1`，配合 RgOne `@rgone/echarts-renderer` 薄插件，更新服务端即刻全员生效） |
| `ticm-query` | 金融市场 | 金融市场资金业务只读查询 + L2 现券成交单导入（`bond_import.py` 台账位于 `/app/data/ticm_bond_import_ledger.db`；使用同步 `def` 适配 `pymysql`/`httpx.Client`） |
| `ruyicha` | 企业尽调 | 封装行内 `rgapi`/`nsec` 企业尽调接口与股权关系图 |
| `policy-query` | 合规制度 | 制度检索双引擎（ZIP/JSON `POLICY_DATA_DIR=/app/data/policy-data` + 只读库） |
| `xiaomishu` | 办公通知 | 企微小秘书卡片推送（支持动态封面 URL 与 `XIAOMISHU_CARD_ALLOWED_HOSTS`） |
| `rgone-portal` | 社区协作 | 门户案例/分享联动（支持 `[[RGONE_CHART:<id>]]` 图文混排与 `RGONE_PUBLIC_URL`） |

---

## 2. 跨仓契约（AI Capability Hub ↔ RgOne）

- **网络与端口**：共享 Docker 网络 `rgone-shared-net`；内网宿主机默认 `HUB_PORT=8002`（容器内 `8080`），`RgOne` 默认 `8001`。
- **认证与上下文透传**：
  - 内部密钥：`HUB_INTERNAL_SERVICE_SECRET` 与 RgOne 的 `CAPABILITY_HUB_INTERNAL_SECRET` 保持一致。
  - `hub-core` 调用 RgOne 内部员工接口解析组织画像，向下游 MCP 透传 `X-Hub-User-Context`；用户个人系统凭据通过 `X-Hub-User-Credentials` 透传。
- **薄插件、厚服务契约**：所有业务校验、图表编排、脱敏规则均留在 `services/*` 服务端实现；变更 `rgone.echarts.v1` 等跨端协议时必须保持对旧版 DSH 插件向后兼容。
- **管理扩展透传契约（`admin-ext` / `admin_extension`）**：子服务在 `manifest.json` 声明可选 `admin_extension` 并经 `@mcp.custom_route` 挂载 `/internal/admin/*`（严禁暴露为 MCP tool）；`hub-core/src/api/admin_ext.py` 通过 `GET/POST /api/v1/services/{service_id}/admin-ext/{subpath}` 统一鉴权、注入 `X-Internal-Secret` 与 `simulate_emp_no` 对应 `X-Hub-User-Context` 后中立透传，不解析业务专属 JSON。

---

## 3. 硬性发版、依赖与内网交付规范

### 3.1 MCP 服务改动强制三步（缺一不可）
凡修改 `services/<service_id>/` 下任意代码或文档（`server.py`、`manifest.json`、`QUICKSTART.md`、`requirements.txt` 等），提交前必须同步递增语义化版本号：
1. 更新 `services/<service_id>/manifest.json` 的 `version`；
2. 同步更新 `services/<service_id>/server.py` 的运行时版本号（独立服务改 `SERVICE_VERSION`；`daas-biz` / `daas-hr` 等薄壳服务改 `MCP_SERVICE_VERSION` 默认值；如该服务 `.env.example` 带版本号也一并同步）；
3. 在 `services/<service_id>/CHANGELOG.md` 顶部新增 `## v<新版本号> (YYYY-MM-DD)`，用 1~3 条简洁中文写明真实变化（严禁占位文本）。

### 3.2 一核多壳热更新红线（防单包漏更新）
- `daas-biz` 与 `daas-hr` 运行时共用 `../daas-query/` 下的 `engine.py` / `policy.py`，但 `package-mcp.py` 打出的单服务 ZIP **不包含 `daas-query/`**；修改公共内核后必须同步更新 `daas-query`（推荐走 `export-offline.sh code` 全量同步 `./services/`），严禁只上传 `daas-biz.zip` 或 `daas-hr.zip` 误以为内核已生效。

### 3.3 文档受众边界（`QUICKSTART.md` vs `README.md`）
- `services/*/QUICKSTART.md` **严格面向业务人员**，固定四段结构：`一句话能做什么`、`使用前准备`、`这样问 AI 就能用`（用 `> ` 引用行生成 RgOne 可点击提示词卡片）、`注意事项`；
- 开发者部署、环境变量与运维排查写在 `README.md` 或 `docs/`，不要混进 `QUICKSTART.md`。

### 3.4 增量代码与 Python 依赖交付（严禁改底座装小依赖）
- **新增/升级服务 Python 依赖**：**不要修改 `services/runner/requirements.txt` 重打 `mcp-runner`**；在对应服务的 `requirements.txt` 声明后，统一走自动化增量依赖流水线：
  - 仅更新代码：`bash scripts/export-offline.sh code`（`< 300KB`）
  - 代码 + 新增依赖：`bash scripts/export-offline.sh code --with-packages` 或 `bash scripts/export-offline.sh packages`（通过 `collect_extra_requirements.py` 打包离线 wheel，内网 `install.sh packages` 解压至 `./data/shared-packages/` 并经 `PYTHONPATH=/shared-packages` 生效）
  - 首次全量部署：`bash scripts/export-offline.sh all linux/amd64`
- **内网路径与热备红线（严禁 `/opt/...`）**：本仓 `/home/projects/ai-capability-hub`，RgOne `/home/projects/rgone`，升级包默认上传 `/home/projects/`；统一热备目录 `/home/projects/backups/sqlite`（宿主机 `crontab` 每日 03:00 调用 `/home/projects/rgone/backup-sqlite.sh` 同时热备 `app.db` 与 `hub.db`）。

---

## 4. 活跃工程债与已知注意点

1. **子进程工作目录陷阱**：`plugin_manager.py` 启动子服务时 `cwd=str(service_dir)`，挂载在 `./data:/app/data` 的规则/数据文件在配置中**必须使用容器绝对路径 `/app/data/...`**，禁止写相对路径。
2. **`hub_jwt_issuer` 变量名统一（P2）**：`hub-core/src/config.py` 字段 `hub_jwt_issuer`（带 `HUB_` 前缀默认读 `HUB_HUB_JWT_ISSUER`）与 `auth.py`/`.env.example` 中的 `HUB_JWT_ISSUER` 不一致，后续可补 `AliasChoices("HUB_JWT_ISSUER", "HUB_HUB_JWT_ISSUER")`。
3. **插件 ZIP 解压防御加固（P2）**：`hub-core/src/gateway/plugin_manager.py` 的 `extract_plugin` 后续可补累计解压体积上限与拒绝 symlink 条目。
4. **超大核心文件拆分**：`hub-core/src/registry/store.py`（~3,711 行）与 `hub-core/src/api/router.py`（~1,770 行）后续大改时按领域拆分子模块。
5. **仓库遗留与双份文档清理（P3）**：`services/python-mcp-demo/MCP插件开发与发布规范.md` 与 `docs/MCP插件开发与发布规范.md` 存在双份维护漂移风险（后续收口为 `docs/` 唯一源）；已下线的 `hub-admin/` 目录（含 `.agent/` 规则）择机从仓库清理，避免误导新窗口。
6. **`ticm-query` 台账并发加固（P3 · 按需）**：若未来演进为高频并发导入，`bond_import.py` 可补 `WAL` + `busy_timeout`。
