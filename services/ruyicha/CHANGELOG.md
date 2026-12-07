# Changelog

## 1.1.1 (2026-12-07)
- 优化 `build_echarts_graph_option` 副标题与排版：新增 `title.subtext`（穿透层数、节点/边数、数据来源与北京制表日期），为 `series[0]` 增加 `top: 72` 顶部留白，调优 `force`（`gravity: 0.18`、`repulsion: 180`、`edgeLength: [70, 130]`、`layoutAnimation: false`）防止节点飞出视口或与标题重叠。

## 1.1.0 (2026-12-07)
- `graph.py` 新增 `build_echarts_graph_option(root_name, genealogy, max_nodes=40)`：基于 BFS 族谱摘要生成标准 ECharts `type="graph"`（`layout="force"`, `roam=True`, `draggable=True`）交互式关系图配置，区分 5 类节点/关系并支持按层数优先截断。
- `get_enterprise_graph` 工具在存在有效节点与边时默认附带 `data.echarts_option` 与强约束 `data.echarts_render_hint`，无需用户额外强调“画图”即可直接出图。

## 1.0.0 (2026-12-07)
- 首次发布如E查企业全景查询 MCP 服务（`ruyicha`），严格遵循 ACH 内置插件规范与零新增外部依赖设计。
- 落地 7 个实测验证可用的企业只读尽调工具：`search_enterprise`、`get_enterprise_profile`、`get_enterprise_governance`、`get_enterprise_investments`、`get_enterprise_changes`、`get_enterprise_risks`、`get_enterprise_graph`。
- 内置 E1/E2/E3/E4 四类响应信封解包、纯 Python BFS 企业族谱最短路径文本化（支持顶层 `edge.type`）、司法执行按诉讼地位汇总防爆、注册资本万元口径统一、全局并发信号量（默认 4）、分层 TTL 缓存、按工号限流及出口 DLP 脱敏。
