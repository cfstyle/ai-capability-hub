# 如E查企业全景查询 MCP 服务 (`ruyicha` v1.0.0)

对接行内 `cappuccino` 的 `rgapi`（只读 `002xxx`）与 `nsec` 存量接口，提供面向对公营销、授信审批与尽调的 7 个企业全景查询工具。

## 架构特点
- **零新增外部依赖**：完全复用 `mcp-runner:latest` 预装库，纯 Python BFS 实现族谱穿透，支持 `ach-code` 轻量包热更新。
- **保护脆弱下游**：全局 `asyncio.Semaphore`（默认 4）、分层 `TTLCache`（4h / 2h / 30m）、单工号每分钟限流（默认 30 次）及 9 位瞬态错误码分级退避重试。
- **安全与合规**：严格白名单 `api_id`（剔除写接口与上游未授权接口）、SQL 元字符清洗、强制脱敏手机/座机/邮箱/身份证/内网 IP，默认保留工商公开自然人姓名便于业务核对（可后台配置开关）。

## 生产配置（RgOne 管理后台）
1. 在 RgOne 后台打开 `ruyicha` 配置抽屉，填入 `RGAPI_BASE_URL`（如 `http://10.x.x.x:8000`）与 `RGAPI_APP_ID`（复用小秘书/RgOne 应用的 `app_id`），确保 `MOCK_MODE=false`。
2. 确认 ACH 宿主机出口 IP 已加入 `rgapi` 对应 `Application` 的白名单且已勾选只读 `002xxx` 接口。
