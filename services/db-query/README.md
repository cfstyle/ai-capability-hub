# db-query（多源数据库受控只读查询 MCP）

基于 FastMCP (`streamable-http`) 与 `SQLAlchemy 2.x` 构建的纯 Python 数据库只读查询能力，支持 **SQLite / MySQL / PostgreSQL / GoldenDB / GBase 8a / GBase 8c**，输出标准 `rows` 对象数组，可直接衔接 `echarts-viz` 完成数据分析与图表展示。

> **权限与纳管说明**：出于行内数据安全管控，`db-query` 的所有数据源连接串均由管理员在后台服务级环境变量中统一纳管并控制只读/表级白名单，个人用户申请使用后无需也不支持填写个人连接串。

## 工具清单（全部 L1 受控只读）

1. `list_datasources`：列出已启用数据源别名、数据库类型及业务说明（隐藏敏感连接信息）。
2. `list_tables(datasource, schema?, keyword?)`：按关键字检索表或视图名称及注释。
3. `describe_table(datasource, table_name)`：返回字段类型、注释及最多 `DB_SAMPLE_ROWS` 行脱敏样例。
4. `execute_readonly_query(datasource, sql, max_rows?)`：执行单条只读 SQL，返回 `{columns, rows, row_count, truncated, execution_ms}`。

## 数据源 JSON 配置示例

在 RgOne 管理后台进入「MCP 服务 → 多源数据库只读查询 → 环境变量」，配置 `DB_DATASOURCES_JSON` 并点击「保存并重启」。保留实际数据库的只读账号权限，并在「在线调试」先调用 `list_datasources` 确认别名，再调用 `list_tables` 验证连库。

没有外部数据库时，可在同一页面打开「启用内置金融演示库」(`MOCK_MODE=true`) 并保存重启，服务会自动加载 `demo_bank`。无已配置数据源且未启用演示库时，`list_datasources` 返回 `count: 0`。

外部数据源配置示例：

```json
{
  "biz_mysql": {
    "type": "mysql",
    "host": "10.10.1.20",
    "port": 3306,
    "database": "biz_mart",
    "username": "ai_readonly",
    "password": "CHANGE_ME",
    "description": "业务数据集市（只读）",
    "allowed_tables": ["branch_kpi", "loan_summary"],
    "masked_columns": ["id_card", "mobile", "account_no"]
  },
  "ods_postgres": {
    "type": "postgresql",
    "host": "10.10.2.30",
    "port": 5432,
    "database": "ods_ro",
    "username": "ai_readonly",
    "password": "CHANGE_ME",
    "description": "PostgreSQL 数仓只读库"
  }
}
```

字段说明：
- `type`：数据库类型（`sqlite` / `mysql` / `postgresql` / `goldendb` / `gbase8a` / `gbase8c`）。
- `host` / `port` / `database` / `username` / `password`：关系型数据库连接参数（`sqlite` 仅需 `path`）。
- `description`：数据源业务说明，展示给助手与调试台。
- `allowed_tables`：可选，允许查询的表名白名单数组；留空则按账号权限读取。
- `masked_columns`：可选，返回结果中自动脱敏掩码的敏感字段名数组。

## 安全控制

- **SQL 只读词法守卫**：仅放行单条 `SELECT` / `WITH ... SELECT` / `SHOW` / `DESC` / `EXPLAIN`，拒绝分号多语句及一切写库、DDL、权限与导出文件关键字。
- **会话只读**：连接检出后自动尝试开启 `READ ONLY` 事务，SQLite 物理文件以 `mode=ro` 只读 URI 打开。
- **行列截断与脱敏**：强制受 `DB_HARD_MAX_ROWS` 限制，单字段超长截断，`masked_columns` 自动掩码，审计日志仅记录工号与 SQL SHA256 摘要。
