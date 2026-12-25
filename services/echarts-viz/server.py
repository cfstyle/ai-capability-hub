from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

# =============================================================================
# 基础运行配置（由 Hub PluginManager 环境变量注入或使用默认值）
# =============================================================================
SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "echarts-viz")
SERVICE_VERSION = "1.1.0"
ARTIFACT_PROTOCOL = "rgone.echarts.v1"
_IMAGE_CLIENTS = frozenset({"onechat", "librechat"})
HOST = os.getenv("MCP_HOST", "127.0.0.1")
PORT = int(os.getenv("MCP_PORT", "8091"))
BEIJING_TZ = timezone(timedelta(hours=8))


def _env_int(name: str, default: int, min_val: int = 1, max_val: int = 10000) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


DEFAULT_THEME = os.getenv("ECHARTS_DEFAULT_THEME", "bank_blue").strip() or "bank_blue"
MAX_ROWS = _env_int("ECHARTS_MAX_ROWS", 500, min_val=10, max_val=5000)
MAX_PIE_SLICES = _env_int("ECHARTS_MAX_PIE_SLICES", 10, min_val=3, max_val=30)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(SERVICE_NAME)

mcp = FastMCP(SERVICE_NAME)

# =============================================================================
# 金融级配色主题（纯 JSON，深浅背景均具高可读性）
# =============================================================================
THEME_PALETTES: Dict[str, List[str]] = {
    "bank_blue": [
        "#1E5EFF", "#00A870", "#F59E0B", "#6366F1", "#EC4899",
        "#06B6D4", "#8B5CF6", "#F97316", "#14B8A6", "#64748B",
    ],
    "emerald": [
        "#0F766E", "#10B981", "#0284C7", "#D97706", "#7C3AED",
        "#E11D48", "#0891B2", "#65A30D", "#EA580C", "#475569",
    ],
    "warm_finance": [
        "#B91C1C", "#D97706", "#1D4ED8", "#047857", "#7C3AED",
        "#DB2777", "#0369A1", "#CA8A04", "#0F766E", "#52525B",
    ],
    "classic": [
        "#5470C6", "#91CC75", "#FAC858", "#EE6666", "#73C0DE",
        "#3BA272", "#FC8452", "#9A60B4", "#EA7CCC", "#6E7074",
    ],
}

CHART_TYPE_LABELS: Dict[str, str] = {
    "bar": "柱状图",
    "horizontal_bar": "条形图",
    "stacked_bar": "堆叠柱状图",
    "line": "折线图",
    "area": "面积图",
    "pie": "饼图",
    "donut": "环形图",
    "scatter": "散点图",
    "radar": "雷达图",
    "combo": "组合图",
    "histogram": "直方图",
}

_NUM_CLEAN_RE = re.compile(r"[,，\s￥$¥€]")


# =============================================================================
# 健康探针（ACH 强校验项）
# =============================================================================
@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "artifact_protocol": ARTIFACT_PROTOCOL,
            "default_theme": DEFAULT_THEME,
            "max_rows": MAX_ROWS,
            "timestamp": datetime.now(BEIJING_TZ).isoformat(),
        },
        status_code=200,
    )


# =============================================================================
# 数据清洗、表格解析与统计辅助函数
# =============================================================================
def _get_palette(theme: Optional[str]) -> Tuple[str, List[str]]:
    selected = (theme or DEFAULT_THEME or "bank_blue").strip().lower()
    if selected not in THEME_PALETTES:
        selected = "bank_blue"
    return selected, THEME_PALETTES[selected]


def _to_float(val: Any) -> Optional[float]:
    """容错解析数值（支持千分位逗号、货币符号、百分号等常见报表格式）。"""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        if math.isnan(val) or math.isinf(val):
            return None
        return float(val)
    text = str(val).strip()
    if not text or text in {"-", "--", "N/A", "n/a", "null", "None", "无"}:
        return None
    cleaned = _NUM_CLEAN_RE.sub("", text)
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1]
    try:
        num = float(cleaned)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except ValueError:
        return None


def _round_num(val: float, digits: int = 4) -> float | int:
    rounded = round(val, digits)
    if float(rounded).is_integer():
        return int(rounded)
    return rounded


def _parse_markdown_table(text: str) -> List[Dict[str, Any]]:
    """解析标准 Markdown 管道表格为对象数组。"""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    pipe_lines = [ln for ln in lines if "|" in ln]
    if len(pipe_lines) < 2:
        return []

    def split_row(row_str: str) -> List[str]:
        s = row_str.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [cell.strip() for cell in s.split("|")]

    headers = split_row(pipe_lines[0])
    if not headers or all(not h for h in headers):
        return []

    start_idx = 1
    sep_cells = split_row(pipe_lines[1])
    if sep_cells and all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) for c in sep_cells if c):
        start_idx = 2

    records: List[Dict[str, Any]] = []
    for ln in pipe_lines[start_idx:]:
        cells = split_row(ln)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        row = {headers[i]: cells[i] for i in range(len(headers)) if headers[i]}
        if any(str(v).strip() for v in row.values()):
            records.append(row)
    return records


def _parse_csv_or_tsv(text: str) -> List[Dict[str, Any]]:
    """解析 CSV 或 TSV 文本为对象数组。"""
    stripped = text.strip()
    if not stripped:
        return []
    sample_line = stripped.splitlines()[0]
    delimiter = "\t" if "\t" in sample_line else ","
    reader = csv.DictReader(io.StringIO(stripped), delimiter=delimiter)
    records: List[Dict[str, Any]] = []
    for row in reader:
        cleaned = {
            str(k).strip(): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
            if k is not None and str(k).strip()
        }
        if cleaned and any(str(v).strip() for v in cleaned.values()):
            records.append(cleaned)
    return records


def _coerce_json_value(value: Any, expected_type: type) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, expected_type):
                return parsed
        except Exception:
            return value
    return value


def _coerce_json_list(value: Any) -> Any:
    return _coerce_json_value(value, list)


def _coerce_json_dict(value: Any) -> Any:
    return _coerce_json_value(value, dict)


def _load_records(
    data: Optional[List[Dict[str, Any]] | str],
    table_text: Optional[str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """统一加载结构化记录（优先 data，其次自动识别 Markdown/CSV/TSV 表格文本）。"""
    if data is not None:
        data = _coerce_json_list(data)
        if isinstance(data, str):
            raw_data = data.strip()
            md_rows = _parse_markdown_table(raw_data)
            if md_rows:
                return md_rows, None
            csv_rows = _parse_csv_or_tsv(raw_data)
            if csv_rows:
                return csv_rows, None
        if not isinstance(data, list) or not data:
            return [], 'data 必须是非空的对象数组，例如 [{"机构": "如城", "存款": 120}]。'
        valid_rows = [r for r in data if isinstance(r, dict) and r]
        if not valid_rows:
            return [], "data 中未包含有效的键值对记录。"
        return valid_rows, None

    if table_text and table_text.strip():
        raw = table_text.strip()
        # 兼容直接传入 JSON 字符串
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    return parsed, None
            except Exception:
                pass
        md_rows = _parse_markdown_table(raw)
        if md_rows:
            return md_rows, None
        csv_rows = _parse_csv_or_tsv(raw)
        if csv_rows:
            return csv_rows, None
        return [], "无法解析 table_text，请提供标准 Markdown 表格、CSV/TSV 文本，或改用 data 参数传入对象数组。"

    return [], "请至少提供 data（对象数组）或 table_text（Markdown/CSV 表格文本）之一。"


def _collect_columns(records: Sequence[Dict[str, Any]]) -> List[str]:
    cols: List[str] = []
    seen = set()
    for row in records:
        for k in row.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
    return cols


def _is_numeric_column(records: Sequence[Dict[str, Any]], col: str) -> bool:
    non_empty = 0
    numeric = 0
    for row in records:
        val = row.get(col)
        if val is None or str(val).strip() == "":
            continue
        non_empty += 1
        if _to_float(val) is not None:
            numeric += 1
    return non_empty > 0 and (numeric / non_empty) >= 0.7


def _infer_fields(
    records: Sequence[Dict[str, Any]],
    chart_type: str,
    x_field: Optional[str],
    y_fields: Optional[List[str]],
) -> Tuple[Optional[str], List[str], Optional[str]]:
    cols = _collect_columns(records)
    if not cols:
        return None, [], "数据记录中未检测到有效列名。"

    numeric_cols = [c for c in cols if _is_numeric_column(records, c)]
    non_numeric_cols = [c for c in cols if c not in numeric_cols]

    resolved_x = x_field.strip() if x_field and x_field.strip() else None
    if resolved_x and resolved_x not in cols:
        return None, [], f"指定的 x_field '{resolved_x}' 不存在于数据列 {cols} 中。"

    if not resolved_x:
        if chart_type == "scatter":
            if len(numeric_cols) < 2:
                return None, [], f"散点图至少需要 2 个数值列，当前仅识别到数值列: {numeric_cols}。"
            resolved_x = numeric_cols[0]
        else:
            resolved_x = non_numeric_cols[0] if non_numeric_cols else cols[0]

    resolved_y: List[str] = []
    if y_fields:
        for yf in y_fields:
            y_clean = str(yf).strip()
            if y_clean not in cols:
                return None, [], f"指定的 y_fields 列 '{y_clean}' 不存在于数据列 {cols} 中。"
            if y_clean not in resolved_y:
                resolved_y.append(y_clean)
    else:
        resolved_y = [c for c in numeric_cols if c != resolved_x]

    if not resolved_y:
        return None, [], f"未识别到可用于绘图的数值列（当前全部列: {cols}），请通过 y_fields 显式指定。"

    return resolved_x, resolved_y, None


def _build_base_title(title: str, subtitle: Optional[str]) -> Dict[str, Any]:
    t: Dict[str, Any] = {
        "text": title.strip(),
        "left": "left",
        "textStyle": {"fontSize": 16, "fontWeight": 600},
    }
    if subtitle and subtitle.strip():
        t["subtext"] = subtitle.strip()
        t["subtextStyle"] = {"fontSize": 12}
    return t


def _compute_cartesian_grid(
    has_title: bool,
    has_subtitle: bool,
    has_y_name: bool,
    has_legend: bool,
    has_zoom: bool,
    rotate: int = 0,
) -> Dict[str, Any]:
    """统一计算直角坐标系图表 grid 边距，防止标题、副标题、轴名称、图例与缩放条重叠。"""
    top = 24
    if has_title:
        top += 34
    if has_subtitle:
        top += 24
    if has_y_name:
        top += 24
    if has_subtitle and has_y_name:
        top = max(top, 104)
    elif has_title and has_y_name:
        top = max(top, 78)

    bottom = 18
    if has_zoom:
        bottom += 36
    if has_legend:
        bottom += 34
    if rotate:
        bottom += 18

    return {
        "top": top,
        "left": 20,
        "right": 24,
        "bottom": bottom,
        "containLabel": True,
    }


def _should_rotate_labels(categories: Sequence[str]) -> int:
    if not categories:
        return 0
    max_len = max(len(str(c)) for c in categories)
    if len(categories) >= 10 or (len(categories) >= 6 and max_len >= 6):
        return 30
    return 0


def _get_inbound_headers() -> Dict[str, str]:
    """统一通过独立 fastmcp 依赖读取网关透传的小写请求头（含自定义 X-Hub-*）。"""
    try:
        from fastmcp.server.dependencies import get_http_headers

        try:
            raw = get_http_headers(include_all=True) or {}
        except TypeError:
            raw = get_http_headers() or {}
        return {str(k).lower(): str(v) for k, v in raw.items()}
    except Exception:
        return {}


def _detect_image_client() -> bool:
    headers = _get_inbound_headers()
    hint = (headers.get("x-hub-client") or "").strip().lower()
    source = (headers.get("x-hub-caller-source") or "").strip().lower()
    return hint in _IMAGE_CLIENTS or source in _IMAGE_CLIENTS


def _should_render_image(output_mode: str) -> bool:
    mode = (output_mode or "auto").strip().lower()
    if mode == "image":
        return True
    if mode == "echarts":
        return False
    return _detect_image_client()


def _wrap_response(
    *,
    chart_type: str,
    title: str,
    theme: str,
    option: Dict[str, Any],
    summary: Dict[str, Any],
    warnings: Optional[List[str]] = None,
    output_mode: str = "auto",
) -> Dict[str, Any]:
    # 强验证：确保 option 100% 纯 JSON 可序列化，杜绝 NaN/Infinity 或非法对象
    option_json = json.dumps(option, ensure_ascii=False, indent=2, allow_nan=False)
    clean_option = json.loads(option_json)
    clean_title = title.strip()
    warning_list = list(warnings or [])

    if _should_render_image(output_mode):
        try:
            from png_renderer import render_echarts_option_to_png

            _png_path, image_url = render_echarts_option_to_png(
                chart_type=chart_type,
                title=clean_title,
                option=clean_option,
            )
            res: Dict[str, Any] = {
                "success": True,
                "artifact_type": ARTIFACT_PROTOCOL,
                "render_mode": "image",
                "chart_type": chart_type,
                "chart_type_label": CHART_TYPE_LABELS.get(chart_type, chart_type),
                "title": clean_title,
                "theme": theme,
                "summary": summary,
                "echarts_option": clean_option,
                "image_url": image_url,
                "markdown_block": f"![{clean_title}]({image_url})",
                "render_hint": (
                    "高清 PNG 图表已生成。你必须在最终回复正文中直接原样输出 markdown_block 中的 "
                    "![标题](图片URL) 图片语法，严禁改写为普通链接，严禁输出 ```echarts 或 JSON 代码块。"
                ),
            }
            if warning_list:
                res["warnings"] = warning_list
            return res
        except Exception as exc:
            logger.warning("PNG rendering failed, falling back to echarts JSON: %s", exc)
            warning_list.append(f"PNG 静态图渲染失败（已回退为 ECharts 配置）: {type(exc).__name__}")

    res = {
        "success": True,
        "artifact_type": ARTIFACT_PROTOCOL,
        "chart_type": chart_type,
        "chart_type_label": CHART_TYPE_LABELS.get(chart_type, chart_type),
        "title": clean_title,
        "theme": theme,
        "summary": summary,
        "echarts_option": clean_option,
        "render_hint": (
            "标准 ECharts 纯 JSON 配置已生成。注意：工具卡片默认折叠在思考步骤中，用户无法直接看到；"
            "你必须在最终回复正文中原样完整输出 markdown_block 中的 ```echarts 代码块，"
            "严禁改写为 ```json，严禁输出“见上方图表”等文字占位符。"
        ),
    }
    if warning_list:
        res["warnings"] = warning_list
    res["markdown_block"] = f"```echarts\n{option_json}\n```"
    return res


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


# =============================================================================
# MCP Tool 1: 通用结构化表格 -> ECharts 图表编译
# =============================================================================
@mcp.tool()
async def build_echarts_chart(
    chart_type: Literal[
        "bar",
        "horizontal_bar",
        "stacked_bar",
        "line",
        "area",
        "pie",
        "donut",
        "scatter",
        "radar",
        "combo",
    ],
    title: str,
    data: Optional[Union[List[Dict[str, Any]], str]] = None,
    table_text: Optional[str] = None,
    x_field: Optional[str] = None,
    y_fields: Optional[Union[List[str], str]] = None,
    series_types: Optional[Union[Dict[str, Literal["bar", "line"]], str]] = None,
    dual_y_axis: bool = False,
    subtitle: Optional[str] = None,
    x_label: Optional[str] = None,
    y_label: Optional[str] = None,
    y2_label: Optional[str] = None,
    unit: Optional[str] = None,
    sort_by: Literal["none", "asc", "desc"] = "none",
    top_n: Optional[int] = None,
    show_labels: bool = True,
    enable_zoom: bool = False,
    theme: Optional[Literal["bank_blue", "emerald", "warm_finance", "classic"]] = None,
    output_mode: Literal["auto", "echarts", "image"] = "auto",
) -> Dict[str, Any]:
    """
    将表格或结构化数据确定性地编译为纯 JSON 标准 ECharts 图表配置（无 JS 函数、可直接交互渲染）。

    适用场景：业务报表可视化、趋势分析、占比结构、多指标对比、柱线双轴组合图等数据出图需求。
    触发关键词：画图、生成图表、可视化、柱状图、条形图、堆叠图、折线图、面积图、饼图、环形图、散点图、雷达图、组合图、echarts。
    工具优先级：只要用户要求展示图表或可视化，必须**优先调用本工具**生成对话内原生交互图表；严禁改用本地 Python/bash 生成包含外部 CDN 的 HTML 文件或 matplotlib 静态截图。

    Args:
        chart_type: 图表类型：bar（柱状图）、horizontal_bar（条形图）、stacked_bar（堆叠柱状图）、line（折线图）、area（面积图）、pie（饼图）、donut（环形图）、scatter（散点图）、radar（雷达图）、combo（柱线组合图）。
        title: 图表主标题（必填，简明概括业务含义）。
        data: 结构化对象数组（与 table_text 二选一），例如 [{"支行": "如城", "存款": 120.5, "贷款": 98.2}]。
        table_text: Markdown 表格或 CSV/TSV 文本（与 data 二选一），将自动解析为结构化记录。
        x_field: 类目/维度列名（散点图为 X 轴数值列名）；留空时自动推断。
        y_fields: 指标数值列名列表；留空时自动识别全部数值列。
        series_types: 仅 combo 组合图生效，按列名指定系列形态（"bar" 或 "line"），默认首列 bar、其余 line。
        dual_y_axis: 是否启用左右双 Y 轴（combo/line/bar 含 2 个及以上指标时适用，第二及后续系列挂右侧 Y 轴）。
        subtitle: 可选副标题（如统计口径、时间区间）。
        x_label: 可选 X 轴名称。
        y_label: 可选左侧 Y 轴名称（默认结合 unit 自动生成）。
        y2_label: 可选右侧 Y 轴名称（dual_y_axis=True 时生效）。
        unit: 可选数值单位，如 "万元"、"亿元"、"%"、"户"。
        sort_by: 按首个数值指标排序：none（保持原序）、asc（升序）、desc（降序）。
        top_n: 可选仅保留前 N 条记录；饼图/环形图超出时自动将剩余合并为「其他」。
        show_labels: 是否在图形上显示数值标签（默认 True；数据点超过 25 个时自动收敛防重叠）。
        enable_zoom: 是否开启底部 dataZoom 缩放滑块（类目数超过 15 时也会自动开启）。
        theme: 配色方案，可选 bank_blue、emerald、warm_finance、classic。
        output_mode: 渲染模式：auto（默认，识别 OneChat/LibreChat 自动输出 PNG 图片，其余端返回 ECharts JSON）、echarts（强制 JSON）、image（强制 PNG）。
    """
    if not title or not title.strip():
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "图表标题 title 不能为空。"}

    data = _coerce_json_list(data)
    y_fields = _coerce_json_list(y_fields)
    series_types = _coerce_json_dict(series_types)

    records, err = _load_records(data, table_text)
    if err:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": err}

    warnings: List[str] = []
    if len(records) > MAX_ROWS:
        warnings.append(f"输入共 {len(records)} 行，已按平台上限截断为前 {MAX_ROWS} 行。")
        records = records[:MAX_ROWS]

    resolved_x, resolved_y, field_err = _infer_fields(records, chart_type, x_field, y_fields)
    if field_err or not resolved_x:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": field_err or "字段推断失败。"}

    selected_theme, palette = _get_palette(theme)
    unit_suffix = (unit or "").strip()
    has_subtitle = bool(subtitle and subtitle.strip())

    # 排序（以首个数值列为基准）
    working_rows = list(records)
    if sort_by in {"asc", "desc"}:
        primary_y = resolved_y[0]
        reverse = sort_by == "desc"
        working_rows.sort(
            key=lambda r: (
                _to_float(r.get(primary_y)) is None,
                _to_float(r.get(primary_y)) or 0.0,
            ),
            reverse=reverse,
        )

    # -------------------------------------------------------------------------
    # 分支 1：饼图 / 环形图
    # -------------------------------------------------------------------------
    if chart_type in {"pie", "donut"}:
        target_y = resolved_y[0]
        if len(resolved_y) > 1:
            warnings.append(f"饼图/环形图仅展示单一指标，已选用首个指标 '{target_y}'。")

        # 按类目聚合去重（避免重复行分裂切片）
        agg: Dict[str, float] = {}
        for r in working_rows:
            cat = str(r.get(resolved_x, "")).strip() or "未命名"
            val = _to_float(r.get(target_y))
            if val is None or val < 0:
                continue
            agg[cat] = agg.get(cat, 0.0) + val

        if not agg:
            return {"success": False, "error_code": "INVALID_PARAMS", "message": f"指标 '{target_y}' 中无有效非负数值，无法绘制饼图。"}

        items = [{"name": k, "value": _round_num(v)} for k, v in agg.items()]
        if sort_by == "none":
            items.sort(key=lambda item: float(item["value"]), reverse=True)

        slice_limit = top_n if (top_n and top_n > 0) else MAX_PIE_SLICES
        if len(items) > slice_limit:
            head = items[: slice_limit - 1]
            tail_sum = sum(float(i["value"]) for i in items[slice_limit - 1 :])
            head.append({"name": "其他", "value": _round_num(tail_sum)})
            warnings.append(f"切片数超过 {slice_limit} 项，已自动将尾部 {len(items) - slice_limit + 1} 项归并为「其他」。")
            items = head

        total_val = sum(float(i["value"]) for i in items)
        radius = ["42%", "70%"] if chart_type == "donut" else "66%"
        value_fmt = f"{{b}}: {{c}}{unit_suffix} ({{d}}%)"
        option: Dict[str, Any] = {
            "color": palette,
            "title": _build_base_title(title, subtitle),
            "tooltip": {"trigger": "item", "formatter": f"{{a}}<br/>{{b}}: {{c}}{unit_suffix} ({{d}}%)"},
            "legend": {"type": "scroll", "bottom": 6, "left": "center"},
            "series": [
                {
                    "name": target_y,
                    "type": "pie",
                    "radius": radius,
                    "center": ["50%", "56%" if has_subtitle else "52%"],
                    "avoidLabelOverlap": True,
                    "itemStyle": {"borderRadius": 6, "borderWidth": 2},
                    "label": {"show": show_labels, "formatter": value_fmt},
                    "data": items,
                }
            ],
        }
        return _wrap_response(
            chart_type=chart_type,
            title=title,
            theme=selected_theme,
            option=option,
            summary={
                "rows": len(records),
                "slices": len(items),
                "metric": target_y,
                "total": _round_num(total_val),
                "unit": unit_suffix,
            },
            warnings=warnings,
            output_mode=output_mode,
        )

    # -------------------------------------------------------------------------
    # 分支 2：散点图
    # -------------------------------------------------------------------------
    if chart_type == "scatter":
        if top_n and top_n > 0:
            working_rows = working_rows[:top_n]
        series_list: List[Dict[str, Any]] = []
        valid_points = 0
        for yf in resolved_y:
            pts: List[List[Any]] = []
            for r in working_rows:
                xv = _to_float(r.get(resolved_x))
                yv = _to_float(r.get(yf))
                if xv is None or yv is None:
                    continue
                pts.append([_round_num(xv), _round_num(yv)])
            valid_points += len(pts)
            series_list.append(
                {
                    "name": yf,
                    "type": "scatter",
                    "symbolSize": 10,
                    "data": pts,
                }
            )
        if valid_points == 0:
            return {"success": False, "error_code": "INVALID_PARAMS", "message": "未找到有效的 (X, Y) 数值坐标点，无法绘制散点图。"}

        scatter_y_name = y_label or (f"{resolved_y[0]} ({unit_suffix})" if unit_suffix else resolved_y[0])
        scatter_grid = _compute_cartesian_grid(
            has_title=True,
            has_subtitle=has_subtitle,
            has_y_name=bool(scatter_y_name),
            has_legend=True,
            has_zoom=False,
        )
        scatter_grid["right"] = 32
        option = {
            "color": palette,
            "title": _build_base_title(title, subtitle),
            "tooltip": {"trigger": "item"},
            "legend": {"type": "scroll", "bottom": 6, "left": "center"},
            "grid": scatter_grid,
            "xAxis": {"type": "value", "name": x_label or resolved_x, "splitLine": {"lineStyle": {"type": "dashed"}}},
            "yAxis": {
                "type": "value",
                "name": scatter_y_name,
                "splitLine": {"lineStyle": {"type": "dashed"}},
            },
            "series": series_list,
        }
        return _wrap_response(
            chart_type=chart_type,
            title=title,
            theme=selected_theme,
            option=option,
            summary={"rows": len(working_rows), "points": valid_points, "x_field": resolved_x, "y_fields": resolved_y},
            warnings=warnings,
            output_mode=output_mode,
        )

    # -------------------------------------------------------------------------
    # 分支 3：雷达图
    # -------------------------------------------------------------------------
    if chart_type == "radar":
        if top_n and top_n > 0:
            working_rows = working_rows[:top_n]
        if len(resolved_y) < 3:
            warnings.append("雷达图建议至少包含 3 个数值指标维度以保证图形美观。")
        indicators: List[Dict[str, Any]] = []
        for yf in resolved_y:
            col_vals = [_to_float(r.get(yf)) for r in working_rows]
            nums = [v for v in col_vals if v is not None]
            max_v = max(nums) if nums else 100.0
            padded_max = _round_num(max_v * 1.15 if max_v > 0 else 100.0)
            indicators.append({"name": yf, "max": padded_max})

        radar_data: List[Dict[str, Any]] = []
        for r in working_rows:
            name = str(r.get(resolved_x, "")).strip() or "未命名"
            vals = [_round_num(_to_float(r.get(yf)) or 0.0) for yf in resolved_y]
            radar_data.append({"name": name, "value": vals})

        option = {
            "color": palette,
            "title": _build_base_title(title, subtitle),
            "tooltip": {"trigger": "item"},
            "legend": {"type": "scroll", "bottom": 6, "left": "center"},
            "radar": {"indicator": indicators, "center": ["50%", "56%" if has_subtitle else "52%"], "radius": "62%"},
            "series": [{"name": title.strip(), "type": "radar", "data": radar_data}],
        }
        return _wrap_response(
            chart_type=chart_type,
            title=title,
            theme=selected_theme,
            option=option,
            summary={"rows": len(working_rows), "indicators": resolved_y},
            warnings=warnings,
            output_mode=output_mode,
        )

    # -------------------------------------------------------------------------
    # 分支 4：直角坐标系类目图（bar / horizontal_bar / stacked_bar / line / area / combo）
    # -------------------------------------------------------------------------
    if top_n and top_n > 0 and len(working_rows) > top_n:
        warnings.append(f"已按 top_n={top_n} 截取前 {top_n} 条记录展示。")
        working_rows = working_rows[:top_n]

    categories = [str(r.get(resolved_x, "")).strip() or f"项{idx + 1}" for idx, r in enumerate(working_rows)]
    is_horizontal = chart_type == "horizontal_bar"
    use_dual_y = (dual_y_axis or (chart_type == "combo" and len(resolved_y) >= 2)) and (not is_horizontal) and len(resolved_y) >= 2
    effective_show_labels = show_labels and (len(categories) * len(resolved_y) <= 28)
    auto_zoom = (enable_zoom or len(categories) > 15) and not is_horizontal

    resolved_types: List[str] = []
    for idx, yf in enumerate(resolved_y):
        if chart_type == "combo":
            s_type = (series_types or {}).get(yf) or ("bar" if idx == 0 else "line")
        elif chart_type in {"line", "area"}:
            s_type = "line"
        else:
            s_type = "bar"
        resolved_types.append(s_type)

    has_bar_and_line = (
        (chart_type == "combo")
        and ("bar" in resolved_types)
        and ("line" in resolved_types)
    )

    series_list = []
    right_y_names: List[str] = []
    for idx, (yf, s_type) in enumerate(zip(resolved_y, resolved_types)):
        values: List[Optional[float | int]] = []
        for r in working_rows:
            v = _to_float(r.get(yf))
            values.append(_round_num(v) if v is not None else None)

        s_cfg: Dict[str, Any] = {
            "name": yf,
            "type": s_type,
            "data": values,
        }
        if s_type == "bar":
            s_cfg["barMaxWidth"] = 42
            if chart_type == "stacked_bar":
                s_cfg["stack"] = "total"
            else:
                s_cfg["itemStyle"] = {
                    "borderRadius": [0, 4, 4, 0] if is_horizontal else [4, 4, 0, 0]
                }
        else:
            s_cfg["smooth"] = True
            s_cfg["symbolSize"] = 6
            if chart_type == "area":
                s_cfg["areaStyle"] = {"opacity": 0.22}

        if use_dual_y:
            bind_right = (s_type == "line") if has_bar_and_line else (idx >= 1)
            if bind_right:
                s_cfg["yAxisIndex"] = 1
                right_y_names.append(yf)

        if effective_show_labels:
            s_cfg["label"] = {
                "show": True,
                "position": "right" if is_horizontal else ("inside" if chart_type == "stacked_bar" else "top"),
                "formatter": f"{{c}}{unit_suffix}" if unit_suffix else "{c}",
            }

        series_list.append(s_cfg)

    axis_name_y1 = y_label or (f"单位: {unit_suffix}" if unit_suffix else "")
    cat_axis: Dict[str, Any] = {
        "type": "category",
        "data": categories,
        "name": x_label or "",
        "axisTick": {"alignWithLabel": True},
    }
    if not is_horizontal:
        rotate = _should_rotate_labels(categories)
        cat_axis["axisLabel"] = {
            "interval": 0,
            "width": 96,
            "overflow": "truncate",
            **({"rotate": rotate} if rotate else {}),
        }
    else:
        rotate = 0
        cat_axis["inverse"] = True
        cat_axis["axisLabel"] = {"interval": 0, "width": 120, "overflow": "truncate"}

    val_axis_1: Dict[str, Any] = {
        "type": "value",
        "name": axis_name_y1,
        "splitLine": {"lineStyle": {"type": "dashed"}},
    }
    if unit_suffix and not use_dual_y:
        val_axis_1["axisLabel"] = {"formatter": f"{{value}}{unit_suffix}"}

    if use_dual_y:
        val_axis_2: Dict[str, Any] = {
            "type": "value",
            "name": y2_label or (right_y_names[0] if right_y_names else resolved_y[1]),
            "splitLine": {"show": False},
        }
        y_axis_cfg: Any = [val_axis_1, val_axis_2]
    else:
        y_axis_cfg = cat_axis if is_horizontal else val_axis_1

    x_axis_cfg: Any = val_axis_1 if is_horizontal else cat_axis

    has_y_name = bool(axis_name_y1) or use_dual_y or is_horizontal
    cartesian_grid = _compute_cartesian_grid(
        has_title=True,
        has_subtitle=has_subtitle,
        has_y_name=has_y_name,
        has_legend=True,
        has_zoom=auto_zoom,
        rotate=rotate,
    )
    cartesian_grid["right"] = 28 if use_dual_y else 24
    option = {
        "color": palette,
        "title": _build_base_title(title, subtitle),
        "tooltip": {
            "trigger": "axis",
            "axisPointer": {"type": "shadow" if chart_type in {"bar", "horizontal_bar", "stacked_bar", "combo"} else "line"},
        },
        "legend": {"type": "scroll", "bottom": 34 if auto_zoom else 6, "left": "center"},
        "grid": cartesian_grid,
        "xAxis": x_axis_cfg,
        "yAxis": y_axis_cfg,
        "series": series_list,
    }
    if auto_zoom:
        option["dataZoom"] = [
            {"type": "inside", "start": 0, "end": 100},
            {"type": "slider", "height": 18, "bottom": 6, "start": 0, "end": 100},
        ]

    return _wrap_response(
        chart_type=chart_type,
        title=title,
        theme=selected_theme,
        option=option,
        summary={
            "rows": len(working_rows),
            "categories": len(categories),
            "x_field": resolved_x,
            "y_fields": resolved_y,
            "dual_y_axis": use_dual_y,
            "unit": unit_suffix,
        },
        warnings=warnings,
        output_mode=output_mode,
    )


# =============================================================================
# MCP Tool 2: 确定性分箱直方图编译
# =============================================================================
@mcp.tool()
async def build_histogram(
    title: str,
    values: Optional[Union[List[Any], str]] = None,
    data: Optional[Union[List[Dict[str, Any]], str]] = None,
    table_text: Optional[str] = None,
    value_field: Optional[str] = None,
    bins: Optional[int] = None,
    custom_edges: Optional[List[float]] = None,
    metric: Literal["count", "percent"] = "count",
    subtitle: Optional[str] = None,
    x_label: Optional[str] = None,
    unit: Optional[str] = None,
    show_stats_in_subtitle: bool = True,
    theme: Optional[Literal["bank_blue", "emerald", "warm_finance", "classic"]] = None,
    output_mode: Literal["auto", "echarts", "image"] = "auto",
) -> Dict[str, Any]:
    """
    对一维数值序列或表格数值列进行确定性分箱统计，计算样本分布指标（均值、中位数、标准差、分位数），
    并生成标准纯 JSON ECharts 直方图配置。避免大模型手算分箱区间出错。

    适用场景：客户年龄、交易金额、贷款期限等连续数值的区间分布与频数/占比统计。
    触发关键词：直方图、分箱、分布图、频数分布、区间占比、histogram。
    工具优先级：需要绘制数值分布直方图时必须**优先调用本工具**；严禁改用本地 Python/bash 生成外部 CDN HTML 或 matplotlib 静态截图。

    Args:
        title: 直方图主标题（必填）。
        values: 一维数值列表（与 data / table_text 三选一），例如 [12.5, 18.0, 21.3, 35.2]。
        data: 结构化对象数组（与 values / table_text 三选一），配合 value_field 提取数值列。
        table_text: Markdown 表格或 CSV/TSV 文本（与 values / data 三选一），配合 value_field 提取数值列。
        value_field: 当使用 data 或 table_text 时指定要统计分布的列名；留空则自动取首个数值列。
        bins: 指定等宽分箱数（2~50）；留空时按 Sturges 公式自动计算最优箱数。
        custom_edges: 可选自定义升序区间边界列表，如 [0, 10, 50, 100, 500]（指定后优先于 bins）。
        metric: 纵轴度量方式：count（频数）或 percent（占比 %）。
        subtitle: 可选自定义副标题。
        x_label: 可选横轴名称。
        unit: 可选横轴数值单位（如 "万元"、"天"、"%"）。
        show_stats_in_subtitle: 是否自动在副标题补充样本量、均值与中位数（默认 True）。
        theme: 配色方案，可选 bank_blue、emerald、warm_finance、classic。
        output_mode: 渲染模式：auto（默认，识别 OneChat/LibreChat 自动输出 PNG 图片，其余端返回 ECharts JSON）、echarts（强制 JSON）、image（强制 PNG）。
    """
    if not title or not title.strip():
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "图表标题 title 不能为空。"}

    nums: List[float] = []
    resolved_field = (value_field or "").strip()

    if values is not None:
        values = _coerce_json_list(values)
        if not isinstance(values, list) or not values:
            return {"success": False, "error_code": "INVALID_PARAMS", "message": "values 必须是非空数组。"}
        nums = [n for n in (_to_float(v) for v in values) if n is not None]
    else:
        records, err = _load_records(data, table_text)
        if err:
            return {"success": False, "error_code": "INVALID_PARAMS", "message": err}
        cols = _collect_columns(records)
        if resolved_field:
            if resolved_field not in cols:
                return {"success": False, "error_code": "INVALID_PARAMS", "message": f"列 '{resolved_field}' 不存在于 {cols} 中。"}
        else:
            numeric_cols = [c for c in cols if _is_numeric_column(records, c)]
            if not numeric_cols:
                return {"success": False, "error_code": "INVALID_PARAMS", "message": f"未识别到数值列（全部列: {cols}），请指定 value_field。"}
            resolved_field = numeric_cols[0]
        nums = [n for n in (_to_float(r.get(resolved_field)) for r in records) if n is not None]

    if len(nums) < 2:
        return {"success": False, "error_code": "INVALID_PARAMS", "message": "有效数值样本不足 2 个，无法生成直方图分布。"}

    warnings: List[str] = []
    sorted_nums = sorted(nums)
    n_total = len(sorted_nums)
    v_min, v_max = sorted_nums[0], sorted_nums[-1]
    mean_val = statistics.fmean(sorted_nums)
    median_val = statistics.median(sorted_nums)
    stdev_val = statistics.stdev(sorted_nums) if n_total >= 2 else 0.0
    p25 = _quantile(sorted_nums, 0.25)
    p75 = _quantile(sorted_nums, 0.75)
    p95 = _quantile(sorted_nums, 0.95)

    # 构造分箱边界
    edges: List[float] = []
    if custom_edges:
        cleaned_edges = sorted({float(e) for e in custom_edges})
        if len(cleaned_edges) < 2:
            return {"success": False, "error_code": "INVALID_PARAMS", "message": "custom_edges 至少需要 2 个不同的递增边界值。"}
        edges = cleaned_edges
    else:
        if v_min == v_max:
            edges = [v_min - 0.5, v_max + 0.5]
            warnings.append("全部样本值完全相同，已自动构造单箱区间。")
        else:
            if bins is not None:
                k = max(2, min(50, int(bins)))
            else:
                # Sturges 公式自动分箱并限制在 [4, 20] 区间
                k = max(4, min(20, int(math.ceil(math.log2(n_total) + 1))))
            step = (v_max - v_min) / k
            edges = [v_min + i * step for i in range(k)] + [v_max]

    bin_count = len(edges) - 1
    counts = [0] * bin_count
    out_of_range = 0
    for val in sorted_nums:
        if val < edges[0] or val > edges[-1]:
            out_of_range += 1
            continue
        placed = False
        for i in range(bin_count):
            lo, hi = edges[i], edges[i + 1]
            if (i < bin_count - 1 and lo <= val < hi) or (i == bin_count - 1 and lo <= val <= hi):
                counts[i] += 1
                placed = True
                break
        if not placed:
            counts[-1] += 1

    if out_of_range > 0:
        warnings.append(f"有 {out_of_range} 条样本超出 custom_edges 范围 [{edges[0]}, {edges[-1]}]，未计入直方图。")

    unit_suffix = (unit or "").strip()
    bin_labels: List[str] = []
    bins_detail: List[Dict[str, Any]] = []
    y_values: List[float | int] = []
    effective_total = sum(counts) or 1

    for i in range(bin_count):
        lo_r = _round_num(edges[i], 2)
        hi_r = _round_num(edges[i + 1], 2)
        right_bracket = "]" if i == bin_count - 1 else ")"
        label = f"[{lo_r}, {hi_r}{right_bracket}"
        pct = _round_num((counts[i] / effective_total) * 100.0, 2)
        bin_labels.append(label)
        y_values.append(pct if metric == "percent" else counts[i])
        bins_detail.append({
            "range": label,
            "min": lo_r,
            "max": hi_r,
            "count": counts[i],
            "percent": pct,
        })

    selected_theme, palette = _get_palette(theme)
    stats_text = (
        f"样本数: {n_total} | 均值: {_round_num(mean_val, 2)}{unit_suffix} | "
        f"中位数: {_round_num(median_val, 2)}{unit_suffix} | 标准差: {_round_num(stdev_val, 2)}"
    )
    final_subtitle = subtitle.strip() if (subtitle and subtitle.strip()) else ""
    if show_stats_in_subtitle:
        final_subtitle = f"{final_subtitle}  ({stats_text})" if final_subtitle else stats_text

    y_name = "占比 (%)" if metric == "percent" else "频数"
    val_fmt = "{c}%" if metric == "percent" else "{c}"
    rotate = _should_rotate_labels(bin_labels)

    hist_grid = _compute_cartesian_grid(
        has_title=True,
        has_subtitle=bool(final_subtitle),
        has_y_name=bool(y_name),
        has_legend=False,
        has_zoom=False,
        rotate=rotate,
    )
    option: Dict[str, Any] = {
        "color": palette,
        "title": _build_base_title(title, final_subtitle),
        "tooltip": {
            "trigger": "axis",
            "axisPointer": {"type": "shadow"},
        },
        "grid": hist_grid,
        "xAxis": {
            "type": "category",
            "name": x_label or (f"{resolved_field} ({unit_suffix})" if (resolved_field and unit_suffix) else resolved_field or unit_suffix),
            "data": bin_labels,
            "axisTick": {"alignWithLabel": True},
            "axisLabel": {
                "interval": 0,
                "width": 96,
                "overflow": "truncate",
                **({"rotate": rotate} if rotate else {}),
            },
        },
        "yAxis": {
            "type": "value",
            "name": y_name,
            "axisLabel": {"formatter": "{value}%"} if metric == "percent" else {},
            "splitLine": {"lineStyle": {"type": "dashed"}},
        },
        "series": [
            {
                "name": y_name,
                "type": "bar",
                "barCategoryGap": "4%",
                "itemStyle": {"borderRadius": [3, 3, 0, 0]},
                "label": {"show": bin_count <= 20, "position": "top", "formatter": val_fmt},
                "data": y_values,
            }
        ],
    }

    return _wrap_response(
        chart_type="histogram",
        title=title,
        theme=selected_theme,
        option=option,
        summary={
            "sample_size": n_total,
            "bins_count": bin_count,
            "metric": metric,
            "stats": {
                "min": _round_num(v_min, 4),
                "p25": _round_num(p25, 4),
                "median": _round_num(median_val, 4),
                "mean": _round_num(mean_val, 4),
                "p75": _round_num(p75, 4),
                "p95": _round_num(p95, 4),
                "max": _round_num(v_max, 4),
                "stdev": _round_num(stdev_val, 4),
            },
            "bins": bins_detail,
        },
        warnings=warnings,
        output_mode=output_mode,
    )


if __name__ == "__main__":
    logger.info(
        "Starting %s v%s on %s:%s (DEFAULT_THEME=%s, MAX_ROWS=%d)",
        SERVICE_NAME,
        SERVICE_VERSION,
        HOST,
        PORT,
        DEFAULT_THEME,
        MAX_ROWS,
    )
    mcp.run(transport="streamable-http", host=HOST, port=PORT)
