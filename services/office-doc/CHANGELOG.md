# 变更日志 (office-doc)

## v1.0.0 (2026-12-25)

- 初始发布通用办公文档助手 MCP 服务（端口 `8092`，遵循 FastMCP Streamable HTTP + `/healthz` 规范）。
- 提供 5 个核心工具：`read_office_document`、`generate_word_doc`、`generate_excel_workbook`、`generate_ppt_deck`、`transform_excel_data`。
- 仅在 `requirements.txt` 声明底座外增量依赖（`python-pptx>=1.0.0`、`pypdf>=4.0.0`），复用 `hub-core` 的 `HUB_ARTIFACTS_DIR` 与 `/mcp-artifacts/` 统一输出下载链接。
