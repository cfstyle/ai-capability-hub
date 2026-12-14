# AI Capability Hub 增量打包与内网无损更新指引

> 完整的双仓联合更新顺序（先 ACH 后 RgOne）、30 秒验收清单与异常回滚方法，请参阅 RgOne 仓库的 [UPGRADE_GUIDE.md](../../RgOne/docs/UPGRADE_GUIDE.md)。

## 1. 打包机生成增量包

- **日常只改 Python / MCP / 文档（推荐）**：使用 `code` 纯代码模式（`< 300KB`，秒级打包，与 CPU 架构无关）；若新增或升级了内置 MCP 服务的 Python 依赖，附加 `--with-packages`（`code --with-packages`）或单独打包 `packages`：
  ```bash
  bash scripts/export-offline.sh code
  # 产物: build/ach-code.tar.gz (+ .sha256)

  # 若同时变更了服务依赖（requirements.txt），附加离线 wheel 包：
  bash scripts/export-offline.sh code --with-packages linux/amd64
  # 或仅导出离线 Python 依赖增量包（packages 模式）：
  bash scripts/export-offline.sh packages linux/amd64
  # 产物: build/ach-packages-amd64.tar.gz (+ .sha256)
  ```
- **仅当新增 Python 依赖或修改 `Dockerfile` 时**：使用 `app` 镜像增量模式：
  ```bash
  bash scripts/export-offline.sh app linux/amd64
  # 产物: build/ach-app-amd64.tar.gz (+ .sha256)
  ```
- 若需首次全量打包（含 `mcp-runner:latest` 底座），执行 `bash scripts/export-offline.sh all linux/amd64`（或无参执行）。
- 上传至内网服务器 `/home/projects/` 目录（与 `/home/projects/ai-capability-hub`、`/home/projects/rgone` 同级）。

## 2. 内网服务器无损升级

> **自动自更新**：新版 `install.sh` 已内置 `code` / `app` 模式自更新能力，直接执行下方 1 条命令即可自动替换为包内最新 `install.sh` 并接力完成升级：

```bash
# 日常纯代码增量升级（推荐）
bash /home/projects/ai-capability-hub/install.sh code /home/projects/ach-code.tar.gz

# 若本次新增了 Python 依赖或修改了 Dockerfile，则改用镜像增量包：
# bash /home/projects/ai-capability-hub/install.sh app /home/projects/ach-app-amd64.tar.gz

# 若仅补充了增量 Python 离线依赖包（packages 模式）：
# bash /home/projects/ai-capability-hub/install.sh packages /home/projects/ach-packages-amd64.tar.gz
```

*(仅当首次从尚不支持自更新的极老版本升级时，先用带 `-C` 的绝对路径命令预解压覆盖新版 `install.sh`：)*
```bash
tar -xzf /home/projects/ach-code.tar.gz -C /home/projects/ai-capability-hub --strip-components=1 ach-code/install.sh
```

**内置防误操作保护**：
1. **环境变量与数据零覆盖**：严禁覆盖现有 `.env`、`./data/`（含 SQLite 与加密凭据）和 `./logs/`。
2. **自定义端口自动保留**：若 `.env` 未显式设置 `HUB_PORT` 但旧 `docker-compose.yml` 映射了自定义端口（如 `8002:8080`），脚本自动提取并写入 `HUB_PORT=8002` 到 `.env`，并在替换旧 `docker-compose.yml` 前留存 `.bak.<timestamp>` 备份。
3. **升级前数据库自动备份**：停止 `hub-core` 后自动将 `./data/hub.db` 备份为 `./data/hub.db.bak.<timestamp>`，再拉起新镜像完成表结构平滑迁移（可通过 `HUB_DB_BACKUP_KEEP` 控制自动保留最近备份份数，默认 `10`；日常每日凌晨 3:00 另由宿主机 `crontab` 调用 `/home/projects/rgone/backup-sqlite.sh` 统一热备至 `/home/projects/backups/sqlite`）。
4. **内置服务无损同步**：仅增量更新官方 `./services/` 内置服务代码，保留通过后台上传的自定义插件目录。
5. **关键新增环境变量核对**：`.env` 支持配置 `HUB_IDE_TOKEN_EXPIRE_DAYS`（默认 `0` 表示 `ide-client` 长效 MCP Token 永久有效，仅受停用/离职水位线吊销）、`HUB_DB_BACKUP_KEEP`（默认 `10`）与 `RGONE_NOTIFY_WEBHOOK_URL`（同机共享网络默认 `http://backend:8000/api/v1/internal/mcp-notify`）。
6. **生效端口验收**：升级完成后自动探测 `http://127.0.0.1:${HUB_PORT}/healthz` 返回 `HTTP 200` 并打印当前生效端口。
