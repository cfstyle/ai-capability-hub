# 变更日志 (xiaomishu)

## v1.1.1 (2026-12-15)

- 新增可选环境变量 `XIAOMISHU_CARD_DEFAULT_PICURL`（默认空），用于非 `/s/` 短链卡片的兜底封面图。
- `send_wecom_card_to_self` 未传入 `picurl` 时自动补全封面图：`/s/` 短链自动推导 `{url}/cover.jpg`，其余链接回退 `XIAOMISHU_CARD_DEFAULT_PICURL`，补全后同样经过 `_validate_card_url` 域名白名单校验。
- `_build_card_desp` 中默认来源标识统一调整为 `来源: One工作台`，保持对外品牌口径一致。

## v1.1.0 (2026-12-14)

- 新增 `send_wecom_card_to_self` 工具，支持通过 `001002` 卡片接口向当前登录员工本人发送带跳转链接的卡片消息。
- 内置 512 字节自适应收敛、域名白名单归一化校验（默认 `one.rg`）、DLP 敏感信息拦截、频率限制与 5 分钟去重（网关拒绝不扣额度，超时不确定态计入防重）、以及 `flag` / `errcode` / `invaliduser` 三层结果判定。
- `/healthz` 探针补充 `card_upstream_configured` 与 `card_allowed_hosts` 可观测字段。

## v1.0.3 (2026-12-14)

- 补充 `QUICKSTART.md` 快速上手教程与工具路由 Docstring 引导，并统一 `manifest.json` 的 `author` 元数据声明。

## v1.0.2 (2026-12-03)

- P0 安全加固：新增不可绕过的单工号白名单硬拦截函数 `_validate_and_build_touser()`，禁止空值、`@all`（忽略大小写）、通配符及多用户分隔符（`|`、`,`、`;`、空白符），严格校验工号格式（默认 `^[0-9]{6,10}$`）。
- 修复 `MOCK_MODE=true` 且处于 HTTP 请求上下文但缺失 `X-Hub-User-Id` 时静默回退到 `MOCK_DEFAULT_USER` 的绕过隐患。
- 移除底层推送函数对多接收人拼接的支持，锁定单人本人推送。
