# Changelog

## v1.2.5 (2026-12-16)

- **修复 `prepare_bond_deal_import` 凭据头透传缺失问题**：将 `manifest.json` 中 `prepare_bond_deal_import` 的 `requires_credentials` 由 `false` 改为 `true`（与 `submit_bond_deal_import` 保持一致），确保网关在预览阶段即透传 `X-Hub-User-Credentials` 请求头，避免自动化/定时任务预览阶段始终返回 `has_personal_credential=false` 并可让未绑定用户提前获知。

## v1.2.4 (2026-12-14)

- **严格对齐 ACH 插件开发红线**：移除 `mcp.server.fastmcp` / `mcp.server.mcpserver` 回退分支，唯一使用独立 `from fastmcp import FastMCP`；全部 12 个 `@mcp.tool()` 工具由同步 `def -> str` + `_dumps(...)` 改造为 `async def -> dict[str, Any]`（通过 `asyncio.to_thread` 卸载阻塞 I/O，直接返回结构化字典）。

## v1.2.3 (2026-12-11)

- **修复个人凭据头读取为空导致写入误报 `INVALID_CREDENTIALS`**：`server.py` 调整为优先导入独立 `fastmcp`（与 `db-query` / `rgone-portal` / `xiaomishu` 保持一致），避免命中 `mcp.server.fastmcp` 导致与 `fastmcp.server.dependencies` 请求上下文隔离；`ticm_live.get_hub_http_headers()` 优先使用 `get_http_request().headers` 并回退 `get_http_headers(include_all=True)`；`get_personal_ticm_credentials()` 兼容 `ticm_userid`/`ticm_password` 与 `username`/`password` 两种键名。

## v1.2.2 (2026-12-11)

- **开放 29 列业务字段二次确认覆盖能力**：`prepare_bond_deal_import` 的 `deals` 与输入表格不再锁死派生字段，支持按笔显式覆盖 `投资组合*`（含 `投资组合`/`投组`/`portfolio` 等别名）、`金融资产分类`、`业务模式`、`指定为FVTPL`、`指定原因`、`申请事由*`、`结算方式*`、`清算类型*` 等 17 个业务列（未传时仍按原默认规则自动填充）。

## v1.2.1 (2026-12-11)

- **对手方映射改为非强制拦截**：`prepare_bond_deal_import` 优先匹配内置 175 条映射表自动规范全称；未命中映射表的新机构/基金产品不再返回 `hold` 阻塞录入，改为按清洗后原文透传进入 `ready` 预览并在 `review_note` 与 `unmapped_counterparties` 中提示人工核对。

## v1.2.0 (2026-12-09)
- **受控 L2 银行间现券成交单解析与导入**：新增 `bond_import.py` 与内置 175 条已验证对手方映射 `data/counterparty_mapping.csv`（支持 `TICM_COUNTERPARTY_MAP_PATH` 扩展与英文半角括号 `()` 强制规范化），提供 `prepare_bond_deal_import`（支持 `xlsx_base64` / `pdf_files` / `raw_texts` / `deals` 四种入口）、`submit_bond_deal_import` 与 `query_bond_import_ledger` 三个 L2 工具。
- **严格读写凭据隔离与多用户 Token 隔离（`ticm_live.py`）**：新增 `resolve_ticm_credentials(require_personal)`（只读优先个人、未绑定无缝兜底公共 `NEW_TICM_*`；写入强制个人绑定，严禁兜底公共账号）；`LiveTICMClient` Token 缓存改造为按 `(base_url, userid)` 键隔离；新增 `download_bond_deal_template` 与 `upload_bond_deal_excel`（仅带 `Authorization`，严禁 `Sign`，`002`/`003` 自动刷新重试一次）。
- **生产安全红线与防重台账**：SQLite 台账按 `deal_id` 唯一索引防重；`confirm_token` 绑定 `X-Hub-User-Id`、10 分钟有效且一次性消费；`001` 含「未进行SPPI测试」自动剔除重传；非 JSON 或超时自动冻结至 `manual` 台账。
- **清单与文档对齐**：`manifest.json`（开启可选 `credential_schema`、声明 3 个 L2 工具与新增环境变量）、`server.py` `SERVICE_VERSION` 与 `QUICKSTART.md` 同步升级至 `1.2.0`。

## v1.1.1 (2026-12-09)
- **审计提问留痕支持**：为 7 个核心资金查询工具（`query_bond_balance`、`query_balance_summary`、`query_investment_income`、`query_trade_ledger`、`trace_bond_lifecycle`、`ticm_live_positions`、`ticm_live_query`）新增可选参数 `user_question: str = ""`，供网关合规审计留痕，不影响原有查询逻辑。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `1.1.1`。

## v1.1.0 (2026-12-07)
- **工作台规范对齐**：重写 `QUICKSTART.md` 为面向业务用户的 One 工作台标准 4 节结构，将开发者部署与配置说明整合入 `README.md`。
- **配置与安全加固**：`manifest.json` 中 `MOCK_MODE` 默认值改为 `false`，补全 `password` / `number` / `select` 字段类型，新增 `NEW_TICM_VERIFY_SSL` 自签证书兼容开关。
- **动态配置与并发安全**：`TICMRepository` 与 `LiveTICMClient` 改为按需动态读取环境变量并在配置变更时自动重建连接；`LiveTICMClient` 强制 `trust_env=False`，增加 `threading.RLock` 保护客户端初始化、token 读写与自动重登；`fetch_module` 支持 `max_rows` 提前终止翻页。
- **去硬编码脱敏**：移除 `SQL_TRADE_LEDGER_SUMMARY` 与 Mock/文档中的真实员工姓名，改为动态汇总并支持可选 `TICM_TRADER_LIST` 排序过滤。
- **协议对齐**：`server.py` 统一 `SERVICE_VERSION = "1.1.0"`，兼容 `mcp.server.mcpserver` / `mcp.server.fastmcp` / `fastmcp` 导入；响应信封同时保留 `ok` 与 `success`。

## 1.0.0 (2026-12-07)
- 首次发布 TICM 金融市场资金业务查询服务（`ticm-query`），包含 6 个本行 MySQL 固化口径工具与 3 个原厂 TICM 实时穿透工具。
