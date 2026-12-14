# daas-query v2.3.2（星环 DAAS 口径血缘与只读查询 MCP）

基于共享引擎 (`engine.py`)、策略治理模块 (`policy.py` + `rules/*.json` 动态受众发现，支持 `tech` / `executive` / `branch` / `hr` 等模式，并衍生一核多壳服务 `daas-hr`) 与独立 `FastMCP` (`streamable-http`) 构建的纯 Python 代理服务，直接运行于 ACH 共享底座 `mcp-runner:latest` 托管进程中（无需独立 JRE 容器），统一对接 `sp-manager-backend` 的 9 个内部只读 MCP 桥接接口（全部工具均支持传入 `user_question` 审计提问字段）。

## 9 个 L1 受控只读工具

### A. 黄金经验库与口径血缘探针（转发 `/api/mcp/golden-sqls/*` 与 `/api/mcp/sp/*`）
0. `search_golden_sql(query, datasource?, limit?)`：查数前优先检索已验证的黄金 SQL 经验库与业务口径（来源含历史问数沉淀与帆软报表），自动透传当前受众模式 `audience_mode`。
1. `search_sp_catalog(keyword, database_name?, active_only?, limit?)`：按中文业务词/跑批表名/过程名检索口径库。
2. `trace_sp_lineage(target, direction?, depth?, active_only?)`：追踪表或存储过程的 1~3 跳上下游血缘。
3. `get_sp_detail(procedure_name, database_name?, include_source?, max_source_chars?)`：获取最新源码、AI 口径说明、审计摘要与读写表。
4. `diagnose_sp_changes(target?, days?, depth?, limit?, max_diff_chars?)`：顺着血缘排查近 N 天版本变更与 Unified Diff 归因。

### B. 星环数仓只读查询（转发 `/api/mcp/daas/*`）
5. `list_datasources()`：列出已授权星环数据源别名与业务说明。
6. `list_tables(datasource, schema?, keyword?, limit?)`：列出符合表策略的星环库表（融合血缘产出表）。
7. `describe_table(datasource, table_name, sample_rows?)`：查看字段类型、注释、脱敏列标记与脱敏样例。
8. `execute_readonly_query(datasource, sql, max_rows?, columns_format?, user_question?, query_stage?)`：执行受控只读 SQL，完成表名静态拦截与内存双自动脱敏，将概要字段前置于 `rows` 返回（可直接传入 `echarts-viz` 画图），并透传问数档案头与 `[QUERY_ARCHIVE]` 日志。

## 后台配置说明

在 RgOne 管理后台「MCP 服务管理 -> daas-query -> 环境变量」中填写：
- `SP_MANAGER_BASE_URL`：`sp-manager-backend` 内网访问地址（如 `http://10.x.x.x:8000`）
- `SP_MANAGER_API_PREFIX`：默认 `/api/mcp`（如后端挂载路径不同可在此调整）
- `SP_MANAGER_API_KEY`：与后端 `MCP_BRIDGE_API_KEY` 一致的密钥（后台加密落库）
- `MOCK_MODE`：联调期可设为 `true`，正式连通后设为 `false`
