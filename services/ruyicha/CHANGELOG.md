# Changelog

## 1.0.0 (2026-12-07)
- 首次发布如E查企业全景查询 MCP 服务（`ruyicha`），严格遵循 ACH 内置插件规范与零新增外部依赖设计。
- 落地 7 个实测验证可用的企业只读尽调工具：`search_enterprise`、`get_enterprise_profile`、`get_enterprise_governance`、`get_enterprise_investments`、`get_enterprise_changes`、`get_enterprise_risks`、`get_enterprise_graph`。
- 内置 E1/E2/E3/E4 四类响应信封解包、纯 Python BFS 企业族谱最短路径文本化（支持顶层 `edge.type`）、司法执行按诉讼地位汇总防爆、注册资本万元口径统一、全局并发信号量（默认 4）、分层 TTL 缓存、按工号限流及出口 DLP 脱敏。
