# 变更日志 (echarts-viz)

## v1.0.4 (2026-12-23)

- 修复 `combo` 图表同时包含 `bar` 与 `line` 且启用双 Y 轴时的右轴绑定逻辑：仅将折线系列绑定至右轴（`yAxisIndex = 1`），所有柱状系列保留在左轴；未传 `y2_label` 时右轴名称优先取首条右轴系列名（回退 `resolved_y[1]`）。
- 新增 `test_combo_multi_bar_and_line_dual_y_axis` 单测覆盖 2 柱 + 1 折线双轴场景。

## v1.0.3 (2026-12-21)

- 加固 `render_hint` 提示文案，明确要求在最终回复正文中原样完整输出 `markdown_block` 中的 ```` ```echarts ```` 代码块，严禁改写为 ```` ```json ```` 或使用文字占位符。
- 移除多余开关 `ECHARTS_INCLUDE_MARKDOWN_BLOCK`（同步清理 `manifest.json`、`.env.example`、`README.md` 与单测），改为固定返回 `markdown_block`。

## v1.0.2 (2026-12-08)

- 将 `build_echarts_chart` 与 `build_histogram` 的 `data`、`y_fields`、`series_types`、`values` 参数类型注解改为显式联合类型（`Optional[Union[..., str]]`），并在函数入口显式调用 `_coerce_json_list` / `_coerce_json_dict` 解析 JSON 字符串（同时兼容 Markdown/CSV 文本），彻底避免大模型将数组/对象序列化为字符串时触发 `type=list_type, input_type=str` 校验失败。
