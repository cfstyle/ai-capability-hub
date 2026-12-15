# 变更日志 (rgone-portal)

## v1.0.5 (2026-12-15)

- `create_analysis_share` 返回字典新增 `cover_url` 字段（`{share_url}/cover.jpg`），并在 Docstring 中补充与 `xiaomishu` 卡片推送联动的参数说明。

## v1.0.4 (2026-12-14)

- 在 `create_analysis_share` 的工具 Docstring 与参数说明中补充 `[[RGONE_CHART:<chart.id>]]` 图文穿插指引与文末兜底说明。

## v1.0.3 (2026-12-14)

- 新增 `create_analysis_share` 工具，支持将分析报告、巡检结论与图表生成 RgOne 行内可交互短链（`/s/xxxx`），供浏览或配合小秘书卡片推送。
- 新增 `RGONE_PUBLIC_URL` 环境变量兜底：显式配置时统一使用该基址拼接 `/s/{short_code}`。

## v1.0.2 (2026-12-14)

- 补充 `QUICKSTART.md` 快速上手教程与工具路由 Docstring 引导，并统一 `manifest.json` 的 `author` 元数据声明。

## v1.0.1 (2026-12-03)

- 兼容 `RGONE_API_BASE_URL` 与 `RGONE_BASE_URL` 环境变量读取（默认 `http://backend:8000`）。
- 将 `RGONE_INTERNAL_SECRET` 设为必填配置项，并完善与 RgOne `.env` 中 `CAPABILITY_HUB_INTERNAL_SECRET` 对齐的中文配置指引与 401/403/缺失密钥排障提示。
