# daas-biz v1.0.1（业务数据分析助手 MCP）

面向全行及分支行一线业务人员的自助取数、报表分析与指标口径解释服务，采用「一核多壳」架构复用 `services/daas-query`（`v2.3.3`）共享引擎（`engine.py`）与策略治理模块（`policy.py` + `rules/business.json`）。

## 架构说明

- `server.py`：极薄启动入口，在导入 `../daas-query/engine.py` 前注入：
  - `MCP_SERVICE_NAME="daas-biz"`
  - `MCP_SERVICE_VERSION="1.0.1"`
  - `DAAS_AUDIENCE_MODE="business"`
  - `DAAS_BUSINESS_ACL_PATH` / `DAAS_ROW_POLICY_PATH`
  - 并调用 `register_biz_guard(BizGuard())` 挂载业务安全守卫。
- 四层安全防线：
  1. **第 0 层（Fail-Closed 身份校验）**：所有 9 个工具强制校验网关透传的 `X-Hub-User-Context`，缺失、匿名（`guest`/`unknown`）或 `is_active !== true` 一律拒绝；支持 `min_seclevel` 整型校验。
  2. **第 1 层（三档 Scope 与 `db2admin.ss_dept` 机构树）**：`bank` 档仅限白名单工号/部门（禁用 `role_keywords`）；`org` 档结合 `exclude_role_keywords` 防助理/科员误提权并展开 9 位机构子树；`self` 档按 8 位工号最小权限兜底；机构树拉取自带 `truncated` 拦截、防环及冷启动 Fail-Closed 保护。
  3. **第 2 层（表级 ACL 与 9 工具协同）**：依据支持 `mtime` 热重载的 `rules/business_acl.json` 控制表级可见性；`list_tables` 基于本地全量目录防 200 行截断；`describe_table` 强制 `sample_rows=0`、剥离样例并注入 `_row_policy_hint`；口径/血缘工具自动标注未授权表并过滤含未授权表的黄金 SQL。
  4. **第 3 & 4 层（`sqlglot` AST 顶层注入 + 列级反绕过）**：兼容 `sp-manager-backend` 约束（绝不使用派生表包裹），强制两段式表名，禁 `RIGHT/FULL/NATURAL/CROSS/USING` 与逗号连接，对顶层 `WHERE` / `LEFT JOIN ON` 执行括号合取注入；禁 `SELECT *`，受保护明文姓名列禁止条件/排序/函数包裹，并跨 CTE/派生表/`UNION` 传播 `AS` 别名至精确全等脱敏。

## 9 个 L1 受控只读工具

1. `search_golden_sql`：检索黄金 SQL 经验库与业务口径，自动过滤引用未授权表的模板。
2. `search_sp_catalog`：按业务词或指标名检索星环存储过程口径，并标注未授权底层表。
3. `trace_sp_lineage`：追踪报表表及存储过程上下游血缘（自动标注未授权表）。
4. `get_sp_detail`：获取存储过程业务口径说明与计算逻辑摘要（自动标注未授权表）。
5. `diagnose_sp_changes`：排查指定表或存储过程近 N 天口径变化与改动归因。
6. `list_datasources`：列出 `business_acl.json` 白名单内已授权的星环数据源。
7. `list_tables`：基于本地授权表目录列出当前业务员可查的数仓表（不受 200 行底层截断影响）。
8. `describe_table`：查看授权表的字段定义与行级/脱敏提示（强制无样例行）。
9. `execute_readonly_query`：执行受控只读 SQL，完成表级 ACL、AST 顶层行级/租户注入、反侧信道拦截、精确姓名与 PII 脱敏、`_presentation_rule` 注入及 `[QUERY_ARCHIVE]` 双留痕。

## 相关文档

- 快速上手：[QUICKSTART.md](./QUICKSTART.md)
- 权限配置参考手册：[CONFIG_REFERENCE.md](./CONFIG_REFERENCE.md)
- 变更日志：[CHANGELOG.md](./CHANGELOG.md)
