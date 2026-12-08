# 全行制度与职责查询 MCP（`policy-query`）

极薄 HTTP 代理架构的制度与职责只读查询服务，通过 `httpx.AsyncClient(trust_env=False)` 统一转发至 `smart-extraction` 的 `/api/mcp/policy/*` 内部只读桥接接口（零本地数据库与 ZIP 解压依赖）。

## 环境变量配置
在 ACH 管理后台服务配置抽屉中维护以下 5 项：
- `SMART_EXTRACTION_BASE_URL`：`smart-extraction` 后端根地址（默认 `http://127.0.0.1:8000`）。
- `SMART_EXTRACTION_API_PREFIX`：桥接路由前缀（默认 `/api/mcp/policy`）。
- `SMART_EXTRACTION_API_KEY`：内部通信密钥（请求头 `X-Internal-Api-Key`），生产必填。
- `SMART_EXTRACTION_TIMEOUT_SECONDS`：单次 HTTP 请求超时秒数（默认 `25`）。
- `MOCK_MODE`：离线演示开关（默认 `false`）。

## 健康检查验收
启动服务后访问 `GET /healthz`，正常返回：
- `version`: `"2.0.0"`
- `mode`: `"proxy"`（或 `"mock"`）
- `bridge_configured`: `true`（以及下游 `overview` 摘要）

## 单元测试
```bash
python3 -m pytest services/policy-query/tests -v
```
