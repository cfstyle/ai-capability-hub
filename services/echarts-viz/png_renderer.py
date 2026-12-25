"""ECharts 纯 JSON option -> 高清 PNG 静态图渲染器（供 OneChat / LibreChat 服务端出图）。"""

from __future__ import annotations

import logging
import math
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

logger = logging.getLogger("echarts-viz.png")

_FONTS_DIR = Path(__file__).resolve().parent / "fonts"
_SYSTEM_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)
_PREFERRED_FONT_FAMILIES = (
    "WenQuanYi Micro Hei",
    "WenQuanYi Zen Hei",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "Microsoft YaHei",
    "SimHei",
    "DejaVu Sans",
)

_SAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")
_FONT_CONFIGURED = False
_CONFIGURED_FONT_FAMILY = "DejaVu Sans"


def _sanitize_filename(title: str, suffix: str = ".png") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (title or "chart").strip()).strip("._")
    if not cleaned:
        cleaned = "chart"
    cleaned = cleaned[:60]
    return f"{cleaned}{suffix}"


def _ensure_matplotlib() -> Any:
    global _FONT_CONFIGURED, _CONFIGURED_FONT_FAMILY
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    if not _FONT_CONFIGURED:
        loaded_names: List[str] = []
        # 1. 优先注册插件自带 fonts/ 目录中的开源中文字体（防 Linux slim 容器方块字）
        if _FONTS_DIR.is_dir():
            for font_file in sorted(_FONTS_DIR.iterdir()):
                if font_file.suffix.lower() in (".ttf", ".ttc", ".otf") and font_file.is_file():
                    try:
                        font_manager.fontManager.addfont(str(font_file))
                        prop = font_manager.FontProperties(fname=str(font_file))
                        loaded_names.append(prop.get_name())
                    except Exception as exc:
                        logger.warning("Failed to load bundled font %s: %s", font_file, exc)

        # 2. 兜底扫描宿主机/容器常见中文字体路径
        if not loaded_names:
            for candidate in _SYSTEM_FONT_CANDIDATES:
                p = Path(candidate)
                if p.is_file():
                    try:
                        font_manager.fontManager.addfont(str(p))
                        prop = font_manager.FontProperties(fname=str(p))
                        loaded_names.append(prop.get_name())
                        break
                    except Exception:
                        continue

        families = list(dict.fromkeys([*loaded_names, *_PREFERRED_FONT_FAMILIES]))
        plt.rcParams["font.sans-serif"] = families
        plt.rcParams["axes.unicode_minus"] = False
        _CONFIGURED_FONT_FAMILY = loaded_names[0] if loaded_names else "DejaVu Sans"
        _FONT_CONFIGURED = True
        if not loaded_names:
            logger.warning(
                "No CJK font found in %s or system paths; Chinese labels may render as boxes in Linux slim containers.",
                _FONTS_DIR,
            )

    return plt


def _get_colors(option: Dict[str, Any]) -> List[str]:
    colors = option.get("color")
    if isinstance(colors, list) and colors:
        return [str(c) for c in colors]
    return ["#1E5EFF", "#00A870", "#F59E0B", "#6366F1", "#EC4899", "#06B6D4"]


def _format_num(val: Any) -> str:
    try:
        num = float(val)
        if abs(num - round(num)) < 1e-6:
            return f"{int(round(num))}"
        return f"{num:.2f}".rstrip("0").rstrip(".")
    except Exception:
        return str(val)


def _extract_title_subtitle(option: Dict[str, Any], fallback_title: str) -> Tuple[str, str]:
    title_obj = option.get("title") or {}
    if isinstance(title_obj, dict):
        return str(title_obj.get("text") or fallback_title), str(title_obj.get("subtext") or "")
    return fallback_title, ""


def _render_pie(fig: Any, ax: Any, option: Dict[str, Any], colors: List[str], chart_type: str) -> None:
    series = (option.get("series") or [{}])[0]
    items = series.get("data") or []
    labels = [str(it.get("name", "")) for it in items]
    values = [max(0.0, float(it.get("value") or 0.0)) for it in items]
    if not any(values):
        ax.text(0.5, 0.5, "无有效数据", ha="center", va="center", fontsize=12)
        ax.axis("off")
        return

    wedge_props = {"width": 0.42, "edgecolor": "white", "linewidth": 1.8} if chart_type == "donut" else {"edgecolor": "white", "linewidth": 1.8}
    wedges, _texts, autotexts = ax.pie(
        values,
        labels=labels,
        colors=colors[: len(values)] if len(values) <= len(colors) else colors,
        autopct="%1.1f%%",
        startangle=90,
        counterclock=False,
        pctdistance=0.78 if chart_type == "donut" else 0.65,
        wedgeprops=wedge_props,
        textprops={"fontsize": 9.5},
    )
    for t in autotexts:
        t.set_fontsize(8.5)
        t.set_color("#1F2937" if chart_type == "donut" else "white")
    ax.axis("equal")
    ax.legend(wedges, labels, loc="upper center", bbox_to_anchor=(0.5, -0.02), ncol=min(4, max(1, len(labels))), frameon=False, fontsize=9)
    del fig


def _render_scatter(ax: Any, option: Dict[str, Any], colors: List[str]) -> None:
    series_list = option.get("series") or []
    for idx, s in enumerate(series_list):
        pts = s.get("data") or []
        xs = [float(p[0]) for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2]
        ys = [float(p[1]) for p in pts if isinstance(p, (list, tuple)) and len(p) >= 2]
        if not xs:
            continue
        ax.scatter(
            xs,
            ys,
            s=64,
            color=colors[idx % len(colors)],
            alpha=0.82,
            edgecolors="white",
            linewidth=0.8,
            label=str(s.get("name") or f"系列{idx + 1}"),
        )
    x_axis = option.get("xAxis") if isinstance(option.get("xAxis"), dict) else {}
    y_axis = option.get("yAxis") if isinstance(option.get("yAxis"), dict) else {}
    ax.set_xlabel(str(x_axis.get("name") or ""), fontsize=10)
    ax.set_ylabel(str(y_axis.get("name") or ""), fontsize=10)
    ax.grid(True, linestyle="--", alpha=0.45)
    if len(series_list) > 0:
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.14), ncol=min(4, len(series_list)), frameon=False, fontsize=9)


def _render_radar(fig: Any, ax: Any, option: Dict[str, Any], colors: List[str]) -> None:
    fig.delaxes(ax)
    pax = fig.add_subplot(111, polar=True)
    radar_cfg = option.get("radar") or {}
    indicators = radar_cfg.get("indicator") or []
    n = len(indicators)
    if n < 2:
        pax.text(0, 0, "维度不足", ha="center", va="center")
        return
    names = [str(ind.get("name", "")) for ind in indicators]
    maxes = [float(ind.get("max") or 100.0) or 100.0 for ind in indicators]
    angles = [2 * math.pi * i / n for i in range(n)]
    angles_closed = angles + [angles[0]]

    series = (option.get("series") or [{}])[0]
    data_items = series.get("data") or []
    for idx, item in enumerate(data_items):
        raw_vals = item.get("value") or []
        norm_vals = [
            max(0.0, min(1.0, float(raw_vals[i]) / maxes[i])) if i < len(raw_vals) else 0.0
            for i in range(n)
        ]
        norm_closed = norm_vals + [norm_vals[0]]
        color = colors[idx % len(colors)]
        pax.plot(angles_closed, norm_closed, color=color, linewidth=2, label=str(item.get("name") or f"项{idx + 1}"))
        pax.fill(angles_closed, norm_closed, color=color, alpha=0.14)

    pax.set_xticks(angles)
    pax.set_xticklabels(names, fontsize=9.5)
    pax.set_yticks([0.25, 0.5, 0.75, 1.0])
    pax.set_yticklabels(["25%", "50%", "75%", "100%"], fontsize=7.5, color="#64748B")
    pax.set_ylim(0, 1.05)
    if data_items:
        pax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.08), ncol=min(4, len(data_items)), frameon=False, fontsize=9)


def _render_cartesian(ax: Any, option: Dict[str, Any], colors: List[str], chart_type: str) -> None:
    series_list = option.get("series") or []
    is_horizontal = chart_type == "horizontal_bar"
    y_axis_raw = option.get("yAxis")
    is_dual_y = isinstance(y_axis_raw, list) and len(y_axis_raw) >= 2
    x_axis_cfg = option.get("xAxis") if isinstance(option.get("xAxis"), dict) else {}
    y_axis_1 = y_axis_raw[0] if is_dual_y else (y_axis_raw if isinstance(y_axis_raw, dict) else {})
    y_axis_2 = y_axis_raw[1] if is_dual_y else {}

    categories = [str(c) for c in (y_axis_1.get("data") if is_horizontal else x_axis_cfg.get("data")) or []]
    n_cats = len(categories)
    xs = list(range(n_cats))

    bar_indices = [i for i, s in enumerate(series_list) if s.get("type") == "bar"]
    is_stacked = chart_type == "stacked_bar"
    n_bar_groups = 1 if is_stacked else max(1, len(bar_indices))
    bar_width = min(0.72 / n_bar_groups, 0.55)

    ax2 = ax.twinx() if (is_dual_y and not is_horizontal) else None
    stack_bottom = [0.0] * n_cats
    bar_slot = 0

    for idx, s in enumerate(series_list):
        name = str(s.get("name") or f"系列{idx + 1}")
        s_type = str(s.get("type") or "bar")
        raw_data = s.get("data") or []
        vals = [float(v) if v is not None else float("nan") for v in raw_data]
        while len(vals) < n_cats:
            vals.append(float("nan"))
        color = colors[idx % len(colors)]
        target_ax = ax2 if (ax2 is not None and s.get("yAxisIndex") == 1) else ax
        show_label = bool((s.get("label") or {}).get("show"))

        if s_type == "bar":
            if is_horizontal:
                pos = [x + (bar_slot - (n_bar_groups - 1) / 2.0) * bar_width for x in xs]
                clean_vals = [0.0 if math.isnan(v) else v for v in vals]
                bars = target_ax.barh(pos, clean_vals, height=bar_width, color=color, label=name, alpha=0.92)
                if show_label:
                    for b, v in zip(bars, vals):
                        if not math.isnan(v):
                            target_ax.text(v, b.get_y() + b.get_height() / 2.0, f" {_format_num(v)}", va="center", ha="left", fontsize=8.5, color="#334155")
                bar_slot += 1
            elif is_stacked:
                clean_vals = [0.0 if math.isnan(v) else v for v in vals]
                bars = target_ax.bar(xs, clean_vals, width=0.58, bottom=stack_bottom, color=color, label=name, alpha=0.92)
                if show_label:
                    for x, b_val, v in zip(xs, stack_bottom, clean_vals):
                        if abs(v) > 0:
                            target_ax.text(x, b_val + v / 2.0, _format_num(v), ha="center", va="center", fontsize=8, color="white")
                stack_bottom = [b + v for b, v in zip(stack_bottom, clean_vals)]
            else:
                pos = [x + (bar_slot - (n_bar_groups - 1) / 2.0) * bar_width for x in xs]
                clean_vals = [0.0 if math.isnan(v) else v for v in vals]
                bars = target_ax.bar(pos, clean_vals, width=bar_width, color=color, label=name, alpha=0.92)
                if show_label:
                    for b, v in zip(bars, vals):
                        if not math.isnan(v):
                            target_ax.text(b.get_x() + b.get_width() / 2.0, v, _format_num(v), va="bottom", ha="center", fontsize=8, color="#334155")
                bar_slot += 1
        else:
            target_ax.plot(xs, vals, color=color, linewidth=2.2, marker="o", markersize=5, label=name)
            if chart_type == "area":
                fill_vals = [0.0 if math.isnan(v) else v for v in vals]
                target_ax.fill_between(xs, fill_vals, 0, color=color, alpha=0.18)
            if show_label:
                for x, v in zip(xs, vals):
                    if not math.isnan(v):
                        target_ax.annotate(_format_num(v), (x, v), textcoords="offset points", xytext=(0, 6), ha="center", fontsize=8, color="#334155")

    if is_horizontal:
        ax.set_yticks(xs)
        ax.set_yticklabels(categories, fontsize=9.5)
        ax.invert_yaxis()
        ax.set_xlabel(str(x_axis_cfg.get("name") or ""), fontsize=10)
        ax.grid(True, axis="x", linestyle="--", alpha=0.45)
    else:
        ax.set_xticks(xs)
        rotate = 28 if (n_cats >= 10 or (n_cats >= 6 and any(len(c) >= 6 for c in categories))) else 0
        ax.set_xticklabels(categories, fontsize=9, rotation=rotate, ha="right" if rotate else "center")
        ax.set_xlabel(str(x_axis_cfg.get("name") or ""), fontsize=10)
        ax.set_ylabel(str(y_axis_1.get("name") or ""), fontsize=10)
        ax.grid(True, axis="y", linestyle="--", alpha=0.45)
        if ax2 is not None:
            ax2.set_ylabel(str(y_axis_2.get("name") or ""), fontsize=10)
            ax2.spines["top"].set_visible(False)

    ax.spines["top"].set_visible(False)
    if ax2 is None:
        ax.spines["right"].set_visible(False)

    handles, labels = ax.get_legend_handles_labels()
    if ax2 is not None:
        h2, l2 = ax2.get_legend_handles_labels()
        handles.extend(h2)
        labels.extend(l2)
    if labels and len(labels) >= 1 and chart_type != "histogram":
        ax.legend(
            handles,
            labels,
            loc="upper center",
            bbox_to_anchor=(0.5, -0.22 if n_cats >= 10 else -0.15),
            ncol=min(4, len(labels)),
            frameon=False,
            fontsize=9,
        )


def resolve_artifacts_config() -> Tuple[Path, str]:
    artifacts_dir = Path((os.getenv("HUB_ARTIFACTS_DIR") or "/app/data/artifacts").strip())
    public_url = (os.getenv("HUB_PUBLIC_ARTIFACTS_URL") or "http://127.0.0.1:8080/artifacts").strip().rstrip("/")
    return artifacts_dir, public_url


def render_echarts_option_to_png(
    *,
    chart_type: str,
    title: str,
    option: Dict[str, Any],
    artifacts_dir: Optional[Path] = None,
    public_artifacts_url: Optional[str] = None,
    dpi: int = 160,
) -> Tuple[Path, str]:
    """将标准 ECharts option 渲染为 PNG 并落盘至 HUB_ARTIFACTS_DIR，返回 (文件路径, image_url)。"""
    plt = _ensure_matplotlib()
    default_dir, default_url = resolve_artifacts_config()
    out_root = artifacts_dir or default_dir
    base_url = (public_artifacts_url or default_url).rstrip("/")

    artifact_id = uuid.uuid4().hex
    filename = _sanitize_filename(title, ".png")
    target_dir = out_root / artifact_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / filename

    fig_w, fig_h = (9.6, 5.8) if chart_type not in {"pie", "donut", "radar"} else (8.2, 5.8)
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)
    fig.patch.set_facecolor("white")
    colors = _get_colors(option)

    try:
        main_title, subtitle = _extract_title_subtitle(option, title)
        if chart_type in {"pie", "donut"}:
            _render_pie(fig, ax, option, colors, chart_type)
        elif chart_type == "scatter":
            _render_scatter(ax, option, colors)
        elif chart_type == "radar":
            _render_radar(fig, ax, option, colors)
        else:
            _render_cartesian(ax, option, colors, chart_type)

        if subtitle:
            fig.suptitle(main_title, fontsize=14, fontweight="bold", y=0.97, color="#0F172A")
            fig.text(0.5, 0.915, subtitle, ha="center", va="center", fontsize=9.5, color="#475569")
            fig.tight_layout(rect=[0.01, 0.06, 0.99, 0.89])
        else:
            fig.suptitle(main_title, fontsize=14, fontweight="bold", y=0.96, color="#0F172A")
            fig.tight_layout(rect=[0.01, 0.06, 0.99, 0.91])

        fig.savefig(str(target_path), format="png", dpi=dpi, facecolor="white", bbox_inches="tight", pad_inches=0.22)
    finally:
        plt.close(fig)

    image_url = f"{base_url}/{artifact_id}/{quote(filename, safe='')}"
    return target_path, image_url
