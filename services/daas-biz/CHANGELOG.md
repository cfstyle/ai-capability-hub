# 变更日志 (daas-biz)

## v1.0.0 (2026-12-18)

- **初始发布（业务版智能问数一核多壳）**：复用 `services/daas-query/engine.py`（v2.3.3）全量暴露 9 个 L1 只读工具，零侵入科技版 `daas-query` 与人力版 `daas-hr`。
- **四层权限与防绕过守卫**：接入 `X-Hub-User-Context` Fail-Closed 身份校验、`business_acl.json`（`mtime` 热加载 + `bank`/`org`/`self` 三档与 `exclude_role_keywords`）、`db2admin.ss_dept` 机构树内存缓存、`sqlglot`（`hive`）顶层 `WHERE`/`LEFT JOIN ON` 括号合取注入，以及跨 CTE/派生表/`UNION` 污点传播脱敏。
- **真实数仓规则集成**：接入 `rules/row_policy.json`（覆盖 2,920 张配置表、255 张 NC 租户 `crt_no='067'` 表及 738 张含明文姓名表），强制精确全等列脱敏并禁用通用长度放行。
