# 变更日志 (daas-biz)

## v1.0.3 (2026-12-23)

- 新增内部管理策略可写路由（均通过 FastMCP `@mcp.custom_route` 挂载，对大模型 `tools/list` 不可见）：`POST /internal/admin/rules/acl/validate`、`POST /internal/admin/rules/acl`、`GET /internal/admin/rules/backups`、`POST /internal/admin/rules/rollback`。
- 新增 `acl_store.py`，复用 `_parse_acl_json` 完整预校验与 Unified Diff 计算，采用 `rules/.backups/` 自动备份（保留 30 份）+ 同目录临时文件 `os.replace` 原子写入 + `acl_audit.jsonl` 操作审计，落盘/回滚后立即清快照并热重载生效；回滚前自动备份当前线上版本，保证完全可逆。

## v1.0.2 (2026-12-22)

- 新增内部只读管理路由 `GET /internal/admin/rules` 与 `POST /internal/admin/dry-run`（通过 FastMCP `@mcp.custom_route` 挂载，对大模型 `tools/list` 不可见），供 ACH `admin-ext` 透传查询生效规则快照与按模拟员工工号试跑表权限/SQL AST 改写。
- `manifest.json` 新增 `admin_extension: "daas-biz-policy"` 声明，版本同步升至 `1.0.2`。

## v1.0.1 (2026-12-22)

- 将服务对外展示名称从「业务人员智能问数（分级行级控权）」调整为「业务数据分析助手」，并优化 `description` 为面向业务人员的表述（补充内部经营分析参考免责声明），`service_id` 保持 `daas-biz` 不变。

## v1.0.0 (2026-12-18)

- **初始发布（业务版智能问数一核多壳）**：复用 `services/daas-query/engine.py`（v2.3.3）全量暴露 9 个 L1 只读工具，零侵入科技版 `daas-query` 与人力版 `daas-hr`。
- **四层权限与防绕过守卫**：接入 `X-Hub-User-Context` Fail-Closed 身份校验、`business_acl.json`（`mtime` 热加载 + `bank`/`org`/`self` 三档与 `exclude_role_keywords`）、`db2admin.ss_dept` 机构树内存缓存、`sqlglot`（`hive`）顶层 `WHERE`/`LEFT JOIN ON` 括号合取注入，以及跨 CTE/派生表/`UNION` 污点传播脱敏。
- **真实数仓规则集成**：接入 `rules/row_policy.json`（覆盖 2,920 张配置表、255 张 NC 租户 `crt_no='067'` 表及 738 张含明文姓名表），强制精确全等列脱敏并禁用通用长度放行。
