# 企业微信小秘书 MCP 插件 (`xiaomishu` v1.0.1)

面向行内 **AI Capability Hub (ACH)** / **RgOne** 平台的标准业务 MCP 插件，提供通过企业微信“小秘书”向当前登录员工本人推送即时工作消息的能力。

## v1.0.1 升级要点

1. **完整声明 `env_schema`**：支持在 RgOne 后台「MCP 服务 → 运行配置」抽屉中直接可视化维护 `MOCK_MODE`、`XIAOMISHU_PUSH_URL`、`XIAOMISHU_MSG_SOURCE`、`XIAOMISHU_API_CONTENT_TYPE` 及加密附加请求头，并一键「保存并重启生效」。
2. **精确对齐 RgOne 内网小秘书报文格式**：默认采用 `POST` JSON `{"touser", "content"}`，首行自动按北京时间附带 `时间: YYYY-MM-DD HH:MM:SS` 与 `来源: RgOne`，并与行内 `errcode` / `success` 返回字段校验保持一致。
3. **补齐 `.env.example` 与单元测试**：可直接放入 `ai-capability-hub/services/xiaomishu/` 统一管理，也可打成 `.zip` 拖入 RgOne 后台热发布。

## 已提供工具

| 工具名 | 说明 | 风险等级 | 二次确认 | 个人凭据 |
| --- | --- | --- | --- | --- |
| `send_wecom_to_self` | 向当前登录员工本人推送企业微信小秘书通知（自动附带时间与 `来源: RgOne`） | `L2` | 是 | 否（读取网关透传的 `X-Hub-User-Id`） |

## 服务级运行配置（`env_schema`）

| 变量名 | 类型 | 默认值 | 加密 | 说明 |
| --- | --- | --- | --- | --- |
| `MOCK_MODE` | `boolean` | `true` | 否 | 模拟模式开关；**切入行内生产务必设为 `false`** |
| `XIAOMISHU_PUSH_URL` | `string` | `""` | 否 | 内网小秘书 POST 推送接口完整地址（必填） |
| `XIAOMISHU_MSG_SOURCE` | `string` | `RgOne` | 否 | 自动拼接的消息来源标识 |
| `XIAOMISHU_INCLUDE_TIMESTAMP` | `boolean` | `true` | 否 | 是否在首行附带北京时间 |
| `XIAOMISHU_API_CONTENT_TYPE` | `select` | `json` | 否 | 下游提交格式：`json` 或 `form` |
| `XIAOMISHU_USER_PREFIX` | `string` | `""` | 否 | 可选接收人工号前缀 |
| `XIAOMISHU_API_TIMEOUT` | `number` | `8.0` | 否 | 下游接口超时时间（秒） |
| `XIAOMISHU_EXTRA_HEADERS_JSON` | `json` | `""` | **是** | 可选附加鉴权 HTTP 请求头（JSON 对象） |

## 热发布与生产切换

1. 将 `xiaomishu-v1.0.1.zip` 上传至 RgOne 后台 **「MCP 能力治理 → MCP 服务 → ZIP 插件发布」**（或直接解压至 `ai-capability-hub/services/xiaomishu/`）。
2. 打开该服务的 **「运行配置」** 抽屉：
   - 将 **模拟模式开关 (`MOCK_MODE`)** 关闭（`false`）；
   - 填入 **内网推送接口地址 (`XIAOMISHU_PUSH_URL`)**；
   - 点击 **「保存并重启生效」**。
3. 前提检查：请确保 `hub-core` 网关已对所有已认证非 guest 调用透传 `X-Hub-User-Id` 请求头，以便免个人凭据工具准确识别当前登录工号。
