# 变更日志 (policy-query)

## v1.0.0 (2026-12-07)

- 初始发布：遵循 ACH 插件规范构建全行制度与职责查询 MCP（6 个 `L1` 只读工具 + 1 个概览 Resource）。
- 支持双源即插即用：`files` 模式直接读取 `smart-extraction` 批量 ZIP/JSON 产物（自动跳过 `*-import.json` 与 `batch-summary.json`）；`db` 模式直连只读数据库（兼容 `confirmed` + `completed`）。
- 内置 59 组 `standard_departments.txt` 部门别名归一化与泛指主体展开、脏枚举清洗、周期/交付物原文正则召回、跨部门定责溯源与外规影响面评估。
