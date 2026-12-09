# Changelog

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
