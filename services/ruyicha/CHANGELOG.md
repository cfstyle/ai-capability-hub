# Changelog

## v1.1.4 (2026-12-14)
- **严格对齐 ACH 插件开发红线**：移除 `mcp.server.fastmcp` / `mcp.server.mcpserver` 回退分支，唯一使用独立 `from fastmcp import Context, FastMCP`。
- **元数据与依赖对齐**：`manifest.json` 补齐 `manifest_version` 与统一 `author`，`requirements.txt` 显式声明 `fastmcp>=2.0.0`，版本号升至 `1.1.4`。

## v1.1.3 (2026-12-09)
- **审计提问留痕支持**：为 7 个核心企业尽调查询工具新增可选参数 `user_question: str = ""`，引导大模型传入用户原始提问供网关合规审计留痕，不影响原有查询逻辑。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `1.1.3`。

## v1.1.2 (2026-12-07)
- **密钥日志脱敏（`client.py`）**：瞬态重试警告日志脱敏 `/rgapi/gateway/***/{api_id}`，严禁任何日志输出明文 `RGAPI_APP_ID`。
- **缓存与重试精准判定（`client.py`）**：`_detect_retry_code` 改为仅检查状态码/错误码字段（`code`/`respCode`/`errorCode`/`retCode`/`status`），写入 TTL 缓存前排除命中重试码或业务失败的响应。
- **自然人姓名脱敏修复（`dlp.py`）**：`mask_person_name=True` 时同步脱敏 `shareholders[*].name`、`managers[*].name` 与 `beneficial_owners[*].name` 中的自然人姓名，企业主体名称保持原样放行。
- **图谱路径结构化解析（`graph.py`）**：`build_genealogy_summary` 附带结构化 `segments`，`build_echarts_graph_option` 优先读取结构化 `segments` 避免职务含括号或企业名含特殊符号时丢边。
- **版本对齐**：`manifest.json` 与 `server.py` `SERVICE_VERSION` 统一升级至 `1.1.2`。

## 1.1.1 (2026-12-07)
- 优化 `build_echarts_graph_option` 副标题与排版：新增 `title.subtext`（穿透层数、节点/边数、数据来源与北京制表日期），为 `series[0]` 增加 `top: 72` 顶部留白，调优 `force`（`gravity: 0.18`、`repulsion: 180`、`edgeLength: [70, 130]`、`layoutAnimation: false`）防止节点飞出视口或与标题重叠。

## 1.1.0 (2026-12-07)
- `graph.py` 新增 `build_echarts_graph_option(root_name, genealogy, max_nodes=40)`：基于 BFS 族谱摘要生成标准 ECharts `type="graph"`（`layout="force"`, `roam=True`, `draggable=True`）交互式关系图配置，区分 5 类节点/关系并支持按层数优先截断。
- `get_enterprise_graph` 工具在存在有效节点与边时默认附带 `data.echarts_option` 与强约束 `data.echarts_render_hint`，无需用户额外强调“画图”即可直接出图。

## 1.0.0 (2026-12-07)
- 首次发布如E查企业全景查询 MCP 服务（`ruyicha`），严格遵循 ACH 内置插件规范与零新增外部依赖设计。
- 落地 7 个实测验证可用的企业只读尽调工具：`search_enterprise`、`get_enterprise_profile`、`get_enterprise_governance`、`get_enterprise_investments`、`get_enterprise_changes`、`get_enterprise_risks`、`get_enterprise_graph`。
- 内置 E1/E2/E3/E4 四类响应信封解包、纯 Python BFS 企业族谱最短路径文本化（支持顶层 `edge.type`）、司法执行按诉讼地位汇总防爆、注册资本万元口径统一、全局并发信号量（默认 4）、分层 TTL 缓存、按工号限流及出口 DLP 脱敏。
