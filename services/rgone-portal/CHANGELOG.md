# 变更日志 (rgone-portal)

## v1.0.2 (2026-12-14)

- 补充 `QUICKSTART.md` 快速上手教程与工具路由 Docstring 引导，并统一 `manifest.json` 的 `author` 元数据声明。

## v1.0.1 (2026-12-03)

- 兼容 `RGONE_API_BASE_URL` 与 `RGONE_BASE_URL` 环境变量读取（默认 `http://backend:8000`）。
- 将 `RGONE_INTERNAL_SECRET` 设为必填配置项，并完善与 RgOne `.env` 中 `CAPABILITY_HUB_INTERNAL_SECRET` 对齐的中文配置指引与 401/403/缺失密钥排障提示。
