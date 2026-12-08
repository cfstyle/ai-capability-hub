# daas-hr v1.0.0（HR 绩效考核数据分析 MCP）

面向人力资源部（党委组织部）的星环 `bcas` 绩效考核数据只读分析与口径查询服务，采用「一核多壳」架构复用 `services/daas-query`（`v2.3.0`）共享引擎 (`engine.py`) 与策略治理模块 (`policy.py` + `rules/hr.json`)。

## 架构说明

- `server.py`：极薄启动入口，在导入 `../daas-query/engine.py` 前注入：
  - `MCP_SERVICE_NAME="daas-hr"`
  - `MCP_SERVICE_VERSION="1.0.0"`
  - `DAAS_AUDIENCE_MODE="hr"`
- 策略基线：默认加载 `../daas-query/rules/hr.json`：
  - 白名单：`^bcas\.[cde]_`（可通过 `DAAS_ALLOW_TABLE_PATTERNS` 环境变量热覆盖）
  - 黑名单：`^bcas\.[ab]_`、`^a_`、`^b_`、`^ods_`、`^dwd_`、`^tmp_`、`_bak$`
  - 行数封顶：`150`
  - 脱敏策略：放行 `salary`、`wage`、`bonus`、`real_name`、`cust_name`、`customername`、`khxm`、`khmc`，同时内容正则兜底继续强制脱敏 18 位身份证号、11 位手机号与 16~19 位银行卡号。

## 9 个 L1 受控只读工具

1. `search_golden_sql`：检索黄金 SQL 经验库与帆软绩效报表口径（自动透传 `audience_mode="hr"`）。
2. `search_sp_catalog`：检索 `bcas` 绩效考核存储过程口径与 `E_`/`C_`/`D_` 跑批表。
3. `trace_sp_lineage`：追踪绩效报表表及存储过程上下游血缘（可透视 `A_`/`B_` 与 `rlzy` 上游口径来源）。
4. `get_sp_detail`：获取存储过程版本号、AI 业务口径说明、读写表与源码。
5. `diagnose_sp_changes`：排查绩效相关存储过程近 N 天代码变更与口径差异。
6. `list_datasources`：列出已授权数据源。
7. `list_tables`：列出符合 `hr` 白/黑名单治理策略的 `bcas` `E_`/`C_`/`D_` 绩效表。
8. `describe_table`：查看绩效表字段结构、脱敏标记与脱敏样例。
9. `execute_readonly_query`：执行受控只读 SQL，完成静态表拦截、脱敏、`_presentation_rule` 注入与 `[QUERY_ARCHIVE]` 留痕。
