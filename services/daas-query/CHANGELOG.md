# 变更日志 (daas-query)

## v2.3.3 (2026-12-18)

- **扩展 `business` 受众模式支持（向后兼容）**：`policy.py` 的 `UserContext` 末尾追加 `dept_code`、`seclevel`、`is_active` 字段；`annotate_restricted_tables` 支持可选 `table_checker` 回调；`desensitize_rows` 新增精确全等匹配 `force_person_mask_columns` 与 `allow_long_unmatched` 模式开关（仅 `business` 模式禁用 `len >= 5` 长度放行）；`apply_presentation_policy` 泛化为 `audience_mode != "tech"`。
- **网关身份上下文解码与可重置守卫钩子**：`engine.py` 新增 `_extract_user_context_header`、`register_biz_guard`/`clear_biz_guard` 及 `rules/business.json` 基线，供 `services/daas-biz` 薄壳挂载四层权限与 `sqlglot` AST 防护（对 `tech` / `executive` / `branch` / `hr` 模式零影响）。

## v2.3.2 (2026-12-14)

- **严格对齐 ACH 插件开发红线**：移除 `mcp.server.fastmcp` / `mcp.server.mcpserver` 回退分支，唯一使用独立 `from fastmcp import Context, FastMCP`。
- **元数据与依赖对齐**：`manifest.json` 补齐 `manifest_version` 与 `author` 声明，`requirements.txt` 对齐 `fastmcp>=2.0.0`，并同步 `user_question` 审计文档说明。

## v2.3.1 (2026-12-09)

- **审计提问留痕增强**：为 `search_golden_sql`、`search_sp_catalog`、`trace_sp_lineage`、`get_sp_detail`、`diagnose_sp_changes` 补充可选参数 `user_question: str = ""`（`execute_readonly_query` 已内置），引导大模型传入用户原始提问供网关合规审计留痕。
- **版本对齐**：`engine.py`、`manifest.json` 与 `test_server.py` 版本统一升至 `2.3.1`。

## v2.3.0 (2026-12-08)

- **新增 HR 绩效受众模式 (`hr`) 与动态受众发现**：`policy.py` 新增 `discover_audience_modes()` 动态扫描 `rules/*.json`（保留 `VALID_AUDIENCE_MODES` 向后兼容），`load_policy()` 结合正则校验 `^[a-z0-9_-]{1,32}$` 与文件存在性检查防路径穿越，新增业务条线只需放置 `rules/<mode>.json` 即可生效；新增受众基线 `rules/hr.json`（`max_rows_cap=150`，默认白名单 `^bcas\.[cde]_`，拦截 `^bcas\.[ab]_` / `^a_` / `^b_` / `^ods_` / `^dwd_` 等底层明细表）。
- **策略引擎增强 (`policy.py`)**：`DaasPolicy` 新增 `mask_exclude_columns` 字段，`effective_mask_columns` 支持从 `DEFAULT_SENSITIVE_COLUMNS` 剔除受众放行列（如 HR 模式保留 `salary`、`wage`、`bonus`、`real_name` 等），同时 `_mask_content_patterns` 内容正则兜底继续强制脱敏 18 位身份证号、11 位手机号与 16~19 位银行卡号；`load_policy()` 支持从 `rules/<mode>.json` 读取默认 `allow_table_patterns`（可被 `DAAS_ALLOW_TABLE_PATTERNS` 环境变量热覆盖）与 `mask_exclude_columns`。
- **呈现规范与薄壳版本支持 (`engine.py`)**：`apply_presentation_policy` 与 `execute_readonly_query` 的 `_presentation_rule` 注入范围扩展至 `{"executive", "branch", "hr"}`；`SERVICE_VERSION` 升至 `2.3.0`，`/healthz` 支持通过 `MCP_SERVICE_VERSION` 环境变量覆盖返回版本号，`search_golden_sql` 自动透传 `audience_mode`。
- **清单对齐 (`manifest.json`)**：版本升至 `2.3.0`，`DAAS_AUDIENCE_MODE` 选项补充 `"hr"`。

## v2.2.1 (2026-12-08)

- **黄金 SQL 数据源白名单二次过滤**：`search_golden_sql`（含 `MOCK_MODE` 与真实转发）在配置 `DAAS_ALLOWED_DATASOURCES` 时，对返回 `items[*]` 中带非空 `datasource` 字段的记录执行 `is_datasource_allowed` 二次过滤并同步更新 `count`，防止未传 `datasource` 时透出非白名单模板。
- **黄金 SQL 受限表打标**：`_collect_candidate_tables_from_payload` 补充扫描顶层及 `items[*].tables_used`，使 `annotate_restricted_tables` 覆盖黄金 SQL 返回的受限表。
- **文档与版本对齐**：移除 `QUICKSTART.md` 标题中的硬编码旧版本号，统一 `manifest.json` 与 `engine.py` 版本为 `2.2.1`。

## v2.2.0 (2026-12-08)

- **接入黄金 SQL 经验库检索闭环**：新增第 9 个 L1 只读工具 `search_golden_sql(query, datasource="", limit=5)`，自动读取当前生效受众模式 `policy.audience_mode`（`tech` / `executive` / `branch`），透传调用 `sp-manager` 的 `GET /golden-sqls/search/`（参数 `q`、`datasource`、`audience_mode`、`limit` 夹紧至 `1~10`）。
- **工具引导与反哺体验优化**：在工具 docstring 与 `manifest.json` 明确引导大模型查数前优先检索历史问数沉淀与帆软报表黄金模板，减少盲目多轮探查。
- **离线演示与向下兼容降级**：补齐 `MOCK_MODE` 下的黄金 SQL 离线样例（含 `title`、`sql_template`、`tables_used`、`caliber_notes`、`source_type`、`table_layer`）；当旧版 `sp-manager` 返回 `404`（`NOT_FOUND`）或不可用（`DOWNSTREAM_UNAVAILABLE`）时，自动优雅降级返回空列表并提示继续使用原有口径/查数链路，不阻断正常业务。

## v2.1.1 (2026-12-07)

- **客户名称列对私打码、对公原样放行**：`DEFAULT_SENSITIVE_COLUMNS` 补充 `customername`、`khmc`、`acct_name`、`acctname`；在 `_mask_by_column_keyword` 中新增对公机构特征词与尾部括号尾号剥离判定，对公主体原样保留，个人姓名（含少数民族间隔点 `·`）精准打码为「姓 + `*`」。
- **夹带敏感号段兜底与审计精准统计**：对公名称中若夹带身份证号、手机号或银行卡号仍强制脱敏；`desensitize_rows` 仅在实际发生值替换时将列名记入 `masked_columns`，避免全对公结果集虚报。

## v2.1.0 (2026-12-07)

- **架构模块化拆分**：引入 `rules/`（`tech.json`、`executive.json`、`branch.json`）受众预设基线、`policy.py` 治理与脱敏引擎及 `engine.py` 共享引擎；`server.py` 精简为极薄入口（100% 向后兼容原有导出符号与测试注入）。
- **受众分层与环境热覆盖**：新增 `DAAS_AUDIENCE_MODE`（`tech` / `executive` / `branch`，默认 `tech`）、`DAAS_MASK_ENABLED`、`DAAS_MAX_ROWS_CAP`（1~500）、`DAAS_ALLOWED_DATASOURCES`、`DAAS_DENY_TABLE_PATTERNS`（与预设黑名单并集叠加）、`DAAS_ALLOW_TABLE_PATTERNS`、`DAAS_MASK_EXTRA_COLUMNS`（与默认敏感列名并集叠加）及预留的 `DAAS_USER_CONTEXT_URL`（5 分钟 TTL 缓存 + 优雅降级）。
- **三处表级/库级静态拦截与防死循环引导**：在 `list_datasources`、`list_tables`、`describe_table` 与 `execute_readonly_query` 接入数据源白名单与 SQL `FROM`/`JOIN` 表名静态拦截；命中禁查规则时返回 `policy_blocked=true`、`retryable=false` 的标准拒绝体，引导模型改查汇总表且严禁编造数据。
- **血缘提前打标（推理层全透明）**：`search_sp_catalog`、`trace_sp_lineage`、`get_sp_detail` 与 `diagnose_sp_changes` 完整保留源码与血缘节点，同时在顶层附加 `restricted_tables` 与 `policy_hint` 提前预警底层受限表；业务模式下自动注入 `_presentation_rule`。
- **内存双自动脱敏**：`describe_table` 样例与 `execute_readonly_query` 结果集启用列名关键词匹配（含追加列）与内容正则兜底（18 位身份证、11 位手机号、16~19 位银行卡）。
- **审计概要前置与问数档案留痕**：`execute_readonly_query` 新增向后兼容参数 `user_question` 与 `query_stage`（`explore`/`final`），通过 `X-Daas-Query-Stage` 与 URL 编码后的 `X-Daas-User-Question` 请求头透传至 `sp-manager`；返回 JSON 将 `ok`、`row_count`、`truncated`、`columns`、`mask_applied`、`masked_columns`、`tables_hit`、`query_stage` 前置于 `rows` 之前，并输出结构化 `[QUERY_ARCHIVE]` 日志。

## v2.0.0

- 纯 Python 轻量代理架构，统一对接 `sp-manager-backend` 的 8 个内部只读 MCP 桥接接口，支持 `MOCK_MODE` 全链路演示。
