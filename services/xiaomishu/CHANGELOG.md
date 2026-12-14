# 变更日志 (xiaomishu)

## v1.0.3 (2026-12-14)

- 补充 `QUICKSTART.md` 快速上手教程与工具路由 Docstring 引导，并统一 `manifest.json` 的 `author` 元数据声明。

## v1.0.2 (2026-12-03)

- P0 安全加固：新增不可绕过的单工号白名单硬拦截函数 `_validate_and_build_touser()`，禁止空值、`@all`（忽略大小写）、通配符及多用户分隔符（`|`、`,`、`;`、空白符），严格校验工号格式（默认 `^[0-9]{6,10}$`）。
- 修复 `MOCK_MODE=true` 且处于 HTTP 请求上下文但缺失 `X-Hub-User-Id` 时静默回退到 `MOCK_DEFAULT_USER` 的绕过隐患。
- 移除底层推送函数对多接收人拼接的支持，锁定单人本人推送。
