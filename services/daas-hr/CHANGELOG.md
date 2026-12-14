# 变更日志 (daas-hr)

## v1.0.2 (2026-12-14)

- **严格对齐 ACH 插件开发红线**：随共享引擎 `daas-query`（`v2.3.2`）移除 `mcp.server.*` 回退导入并对齐 `fastmcp>=2.0.0` 依赖声明。
- **元数据对齐**：`manifest.json` 补齐 `manifest_version` 与 `author` 声明，版本号升至 `1.0.2`。

## v1.0.1 (2026-12-09)

- **审计提问留痕增强**：随共享引擎 `daas-query`（`v2.3.1`）同步为 `search_golden_sql`、`search_sp_catalog`、`trace_sp_lineage`、`get_sp_detail`、`diagnose_sp_changes` 补充可选参数 `user_question: str = ""`，供网关合规审计留痕。
- **版本对齐**：`server.py` `MCP_SERVICE_VERSION` 与 `manifest.json` 版本号统一升至 `1.0.1`。

## v1.0.0 (2026-12-08)

- **初始发布（一核多壳架构）**：基于 `services/daas-query`（v2.3.0）共享引擎衍生面向人力资源部（党委组织部）的独立 MCP 服务 `daas-hr`，`server.py` 极薄入口默认注入 `MCP_SERVICE_NAME=daas-hr`、`MCP_SERVICE_VERSION=1.0.0` 与 `DAAS_AUDIENCE_MODE=hr`。
- **HR 绩效分层治理**：默认限定查询 `bcas` 库 `E_` 报表层及 `C_`/`D_` 跑批汇总表（`^bcas\.[cde]_`），屏蔽 `A_`/`B_` 底表与 `ods_`/`dwd_` 明细表，单次查询上限 `150` 行。
- **薪酬放行与 PII 强制兜底**：在绩效分析场景放行 `salary`、`wage`、`bonus`、`real_name` 等列以便开展考核分析，同时通过内容正则强制脱敏 18 位身份证号、11 位手机号与 16~19 位银行卡号。
- **9 个 L1 只读工具与图表联动**：复用 `search_golden_sql`、`search_sp_catalog`、`trace_sp_lineage`、`get_sp_detail`、`diagnose_sp_changes`、`list_datasources`、`list_tables`、`describe_table`、`execute_readonly_query`，可直接衔接 `echarts-viz` 生成绩效对比与趋势图表。
