# 变更日志 (db-query)

## v1.0.2 (2026-12-14)

- **审计提问留痕增强**：为 `list_datasources`、`list_tables`、`describe_table`、`execute_readonly_query` 补充 `user_question: str = ""` 审计参数。
- **元数据与上手文档对齐**：补齐 `manifest_version` 与 `author` 声明，并完善 `QUICKSTART.md` 工具引导说明。

## v1.0.1 (2026-12-03)

- 明确服务权限模型说明：在 `manifest.json` 与文档中显式注明所有数据源由管理员统一纳管并控制只读/表级权限，个人用户无需填写连接串。
- 完善 `DB_DATASOURCES_JSON` 多数据源配置示例（包含 MySQL 与 PostgreSQL 双库示例）与字段说明，补充双数据源并发查询单元测试。
