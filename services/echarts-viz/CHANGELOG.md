# 变更日志 (echarts-viz)

## v1.0.2 (2026-12-08)

- 将 `build_echarts_chart` 与 `build_histogram` 的 `data`、`y_fields`、`series_types`、`values` 参数类型注解改为显式联合类型（`Optional[Union[..., str]]`），并在函数入口显式调用 `_coerce_json_list` / `_coerce_json_dict` 解析 JSON 字符串（同时兼容 Markdown/CSV 文本），彻底避免大模型将数组/对象序列化为字符串时触发 `type=list_type, input_type=str` 校验失败。
