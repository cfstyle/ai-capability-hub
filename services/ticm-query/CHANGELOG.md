# 变更日志 (ticm-query)

## v1.0.0 (2026-12-07)

- 初始发布：遵循 ACH 插件规范构建金融市场部 TICM 只读查询 MCP（9 个 `L1` 工具 + 2 个语义 Resource）。
- 本行固化口径（6 工具）：`check_data_freshness`、`query_bond_balance`、`query_balance_summary`（强制区分 `visible`/`template` 两套浮盈公式）、`query_investment_income`（含 `计税填报` 行与 B1/B2 边界提示）、`query_trade_ledger`、`trace_bond_lifecycle`（显式标出 `flag=2` 抹账行）。
- 跨行/实时穿透（3 工具）：`ticm_connection_status`、`ticm_live_positions`、`ticm_live_query`，内置纯 Python + OpenSSL 双层 SM3 签名（零外部国密库依赖）与机构白名单/分页防重护栏。
