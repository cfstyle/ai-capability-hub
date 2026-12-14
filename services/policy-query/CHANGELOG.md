# Changelog

## v2.0.4 (2026-12-14)
- **严格对齐 ACH 插件开发红线**：移除 `mcp.server.fastmcp` / `mcp.server.mcpserver` 回退分支，唯一使用独立 `from fastmcp import Context, FastMCP`。
- **元数据对齐**：补齐 `manifest.json` 的 `manifest_version` 字段并同步版本号至 `2.0.4`。

## v2.0.3 (2026-12-11)
- **修复 FastMCP 框架导入顺序与请求头读取**：`server.py` 改为优先导入独立 `fastmcp`（避免命中 `mcp.server.fastmcp` 导致与 `fastmcp.server.dependencies` 上下文隔离），`_get_hub_user_id()` 优先读取 `get_http_request().headers` 并兼容回退 `get_http_headers(include_all=True)`。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `2.0.3`。

## v2.0.2 (2026-12-09)
- **审计提问留痕支持**：为 7 个核心制度查询工具新增可选参数 `user_question: str = ""`，引导大模型传入用户原始提问供网关合规审计留痕，不影响原有查询逻辑。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `2.0.2`。

## v2.0.1 (2026-12-08)
- **对齐全文检索字符上限**：`read_policy_fulltext` 的 `max_chars` 夹紧范围调整为 `100~8000`（`_parse_int(max_chars, 6000, 100, 8000)`），与 `smart-extraction` `/api/mcp/policy/fulltext` 的 `le=8000` 校验严格一致，避免模型传入更大值触发 422 报错。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `2.0.1`。

## v2.0.0 (2026-12-07)
- **极薄 HTTP 代理重构**：移除本地 `store.py` 与 `departments.py`（不再直连数据库或解压制度 ZIP），精简 `requirements.txt` 为仅含基础运行时与 `httpx`；所有查询统一通过 `httpx.AsyncClient(trust_env=False)` 转发至 `smart-extraction` 的 `/api/mcp/policy/*` 只读桥接接口，携带 `X-Internal-Api-Key` 与透传 `X-Hub-User-Id`。
- **新增制度原文查阅能力**：新增 `read_policy_fulltext` 工具（对接 `GET /api/mcp/policy/fulltext`），`find_duty_owner` 补充 `use_semantic` 语义定责开关。
- **规范化配置与错误映射**：统一错误码（`INVALID_CREDENTIALS`、`NOT_FOUND`、`AMBIGUOUS_POLICY`、`INVALID_ARGUMENT`、`DOWNSTREAM_UNAVAILABLE`），返回体同时保留 `ok` 与 `success`；`env_schema` 精简为 5 项并严格对齐 `password`/`number`/`boolean`/`string` 控件类型。
- **工作台文档对齐**：按 One 工作台 4 段业务用户规范重写 `QUICKSTART.md`，更新 `README.md` 与 `manifest.json`（`v2.0.0`）。

## 1.0.0 (2026-12-07)
- 首次发布全行制度与职责查询服务（`policy-query`），包含 6 个制度只读查询工具与本地双引擎支持。
