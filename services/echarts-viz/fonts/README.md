# 中文字体目录

Linux `python:3.11-slim` 基础镜像默认不包含中文字体。打包 `echarts-viz` v1.1.0（供 OneChat / LibreChat 服务端渲染 PNG）前，请将至少一份开源中文字体文件（如以下任一）放入本目录：

- `wqy-microhei.ttc`（WenQuanYi Micro Hei，Apache-2.0 / GPL，推荐轻量体积）
- `NotoSansSC-Regular.ttf` / `NotoSansSC-Regular.otf`（Google Noto Sans SC，SIL OFL 1.1）

`png_renderer.py` 启动时会自动扫描本目录下的 `.ttf` / `.ttc` / `.otf` 并通过 `matplotlib.font_manager.fontManager.addfont(...)` 注册。
