# ECharts 数据可视化 MCP 插件 (`echarts-viz` v1.0.0)

面向行内 **AI Capability Hub (ACH)** / **RgOne** 平台的标准只读数据可视化 MCP 插件（`L0` 全员可用、免个人凭据、零外部 CDN/Node 依赖）。

负责将模型分析出的表格或结构化业务数据做**确定性清洗、排序聚合、直方图分箱与统计计算**，输出符合 `rgone.echarts.v1` 协议的 **100% 纯 JSON 标准 ECharts Option**，配合 RgOne 私有插件市场分发的 `@rgone/echarts-renderer` DSH 客户端插件，在对话内直接渲染可交互图表。

## 已提供工具

| 工具名 | 说明 | 风险等级 | 二次确认 | 个人凭据 |
| --- | --- | --- | --- | --- |
| `build_echarts_chart` | 表格/结构化数据转柱状/条形/堆叠/折线/面积/饼图/环形/散点/雷达/双轴组合图 | `L0` | 否 | 否 |
| `build_histogram` | 数值分布确定性分箱直方图（支持 Sturges 自动分箱、等宽分箱、自定义区间、频数/占比切换与分布摘要） | `L0` | 否 | 否 |

## 与 DSH 前端插件的协议约定 (`rgone.echarts.v1`)

每次成功调用返回的 JSON 结构均包含以下顶层字段，供 `@rgone/echarts-renderer` 精确识别：
- `artifact_type`: 固定 `"rgone.echarts.v1"`
- `chart_type` / `chart_type_label`: 图表类型标识与中文名
- `title`: 图表主标题
- `theme`: 配色主题
- `summary`: 数据行数、汇总统计或分箱明细
- `echarts_option`: 严格无 JS 函数、可直接传入 `echarts.setOption(...)` 的纯 JSON 对象
- `markdown_block`: 可选 ```` ```echarts ```` 围栏块。工具卡片直接消费 `echarts_option`，默认不附带副本。需要正文围栏时设置 `ECHARTS_INCLUDE_MARKDOWN_BLOCK=true`。
