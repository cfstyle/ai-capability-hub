from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


def test_bar_from_markdown_table() -> None:
    md = """
    | 支行 | 存款(亿元) | 贷款(亿元) |
    | --- | --- | --- |
    | 如城支行 | 128.5 | 96.2 |
    | 东陈支行 | 84.3 | 61.0 |
    | 丁堰支行 | 63.1 | 49.8 |
    """
    res = asyncio.run(
        server.build_echarts_chart(
            chart_type="bar",
            title="各支行存贷款对比",
            table_text=md,
            unit="亿元",
            sort_by="desc",
        )
    )
    assert res["success"] is True
    assert res["artifact_type"] == "rgone.echarts.v1"
    opt = res["echarts_option"]
    assert opt["xAxis"]["data"] == ["如城支行", "东陈支行", "丁堰支行"]
    assert len(opt["series"]) == 2
    assert opt["series"][0]["data"] == [128.5, 84.3, 63.1]
    assert "markdown_block" in res
    header, *lines, footer = res["markdown_block"].splitlines()
    assert header == "```echarts" and footer == "```"
    assert json.loads("\n".join(lines)) == opt
    assert "严禁改写为 ```json" in res["render_hint"]
    assert not hasattr(server, "INCLUDE_MARKDOWN_BLOCK")
    # 确认 100% 纯 JSON 无 NaN
    json.dumps(opt, allow_nan=False)


def test_markdown_block_always_included() -> None:
    result = asyncio.run(server.build_histogram(title="样本分布", values=[1, 2, 3]))
    header, *lines, footer = result["markdown_block"].splitlines()
    assert header == "```echarts" and footer == "```"
    assert json.loads("\n".join(lines)) == result["echarts_option"]


def test_pie_merges_tail_into_other() -> None:
    rows = [{"渠道": f"渠道{i}", "交易笔数": (15 - i) * 10} for i in range(1, 13)]
    res = asyncio.run(
        server.build_echarts_chart(
            chart_type="donut",
            title="交易渠道占比",
            data=rows,
            top_n=5,
            unit="笔",
        )
    )
    assert res["success"] is True
    pie_data = res["echarts_option"]["series"][0]["data"]
    assert len(pie_data) == 5
    assert pie_data[-1]["name"] == "其他"


def test_combo_dual_y_axis() -> None:
    rows = [
        {"月份": "1月", "新增授信": "1,200", "增长率": "12.5%"},
        {"月份": "2月", "新增授信": "1,450", "增长率": "20.8%"},
    ]
    res = asyncio.run(
        server.build_echarts_chart(
            chart_type="combo",
            title="授信规模与增速",
            data=rows,
            dual_y_axis=True,
        )
    )
    assert res["success"] is True
    opt = res["echarts_option"]
    assert isinstance(opt["yAxis"], list) and len(opt["yAxis"]) == 2
    assert opt["series"][0]["type"] == "bar"
    assert opt["series"][1]["type"] == "line"
    assert opt["series"][1]["yAxisIndex"] == 1


def test_combo_multi_bar_and_line_dual_y_axis() -> None:
    rows = [
        {"月份": "1月", "存款(亿元)": 120.5, "贷款(亿元)": 95.2, "存贷比(%)": 79.0},
        {"月份": "2月", "存款(亿元)": 132.0, "贷款(亿元)": 104.8, "存贷比(%)": 79.4},
    ]
    res = asyncio.run(
        server.build_echarts_chart(
            chart_type="combo",
            title="存贷款规模与存贷比",
            data=rows,
            y_fields=["存款(亿元)", "贷款(亿元)", "存贷比(%)"],
            series_types={
                "存款(亿元)": "bar",
                "贷款(亿元)": "bar",
                "存贷比(%)": "line",
            },
            dual_y_axis=True,
        )
    )
    assert res["success"] is True
    opt = res["echarts_option"]
    assert isinstance(opt["yAxis"], list) and len(opt["yAxis"]) == 2
    assert len(opt["series"]) == 3

    bar_series = [s for s in opt["series"] if s["type"] == "bar"]
    line_series = [s for s in opt["series"] if s["type"] == "line"]
    assert len(bar_series) == 2
    assert len(line_series) == 1
    for s in bar_series:
        assert s.get("yAxisIndex") != 1
    assert line_series[0]["yAxisIndex"] == 1
    assert opt["yAxis"][1]["name"] == "存贷比(%)"


def test_multiclient_onechat_switches_to_png_and_dsh_unchanged(tmp_path: Path, monkeypatch) -> None:
    rows = [
        {"支行": "如城", "存款": 120, "贷款": 90},
        {"支行": "东陈", "存款": 85, "贷款": 65},
    ]
    # 1. 默认 / DSH 客户端 -> 原样返回 ```echarts JSON（零回归）
    monkeypatch.setattr(server, "_get_inbound_headers", lambda: {"x-hub-client": "dsh", "x-hub-caller-source": "ide-client"})
    res_dsh = asyncio.run(
        server.build_echarts_chart(chart_type="bar", title="存贷对比", data=rows, output_mode="auto")
    )
    assert res_dsh["success"] is True
    assert res_dsh["markdown_block"].startswith("```echarts\n")
    assert "image_url" not in res_dsh

    # 2. OneChat 客户端 -> 调用 png_renderer 输出 ![标题](image_url)
    fake_png = tmp_path / "chart.png"
    fake_png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    import types

    fake_mod = types.SimpleNamespace(
        render_echarts_option_to_png=lambda **kwargs: (fake_png, "http://hub.test/mcp-artifacts/abc/chart.png")
    )
    monkeypatch.setitem(sys.modules, "png_renderer", fake_mod)
    monkeypatch.setattr(server, "_get_inbound_headers", lambda: {"x-hub-client": "onechat", "x-hub-caller-source": "librechat"})
    res_onechat = asyncio.run(
        server.build_echarts_chart(chart_type="bar", title="存贷对比", data=rows, output_mode="auto")
    )
    assert res_onechat["success"] is True
    assert res_onechat["render_mode"] == "image"
    assert res_onechat["image_url"] == "http://hub.test/mcp-artifacts/abc/chart.png"
    assert res_onechat["markdown_block"] == "![存贷对比](http://hub.test/mcp-artifacts/abc/chart.png)"

    # 3. 显式 output_mode="echarts" 在 OneChat 下仍强制返回 JSON
    res_force_json = asyncio.run(
        server.build_echarts_chart(chart_type="bar", title="存贷对比", data=rows, output_mode="echarts")
    )
    assert res_force_json["markdown_block"].startswith("```echarts\n")


def test_histogram_auto_and_custom_bins() -> None:
    vals = [5, 12, 18, 22, 25, 31, 45, 58, 62, 74, 88, 95, 120, 145]
    res = asyncio.run(
        server.build_histogram(
            title="单笔贷款金额分布",
            values=vals,
            custom_edges=[0, 20, 50, 100, 150],
            metric="percent",
            unit="万元",
        )
    )
    assert res["success"] is True
    assert res["artifact_type"] == "rgone.echarts.v1"
    bins = res["summary"]["bins"]
    assert [b["count"] for b in bins] == [3, 4, 5, 2]
    assert round(sum(b["percent"] for b in bins), 1) == 100.0
    assert res["echarts_option"]["series"][0]["type"] == "bar"


def test_layout_guardrails_and_no_toolbox() -> None:
    rows = [{"机构": "A支行长名称测试", "存款": 100}, {"机构": "B支行", "存款": 80}]
    res_sub = asyncio.run(
        server.build_echarts_chart(
            chart_type="bar",
            title="主标题",
            subtitle="副标题",
            data=rows,
            unit="亿元",
        )
    )
    opt_sub = res_sub["echarts_option"]
    assert opt_sub["grid"]["top"] >= 104
    assert opt_sub["grid"]["containLabel"] is True
    assert "toolbox" not in opt_sub
    assert opt_sub["xAxis"]["axisLabel"]["overflow"] == "truncate"

    res_no_sub = asyncio.run(
        server.build_echarts_chart(
            chart_type="bar",
            title="主标题",
            data=rows,
            unit="亿元",
        )
    )
    assert res_no_sub["echarts_option"]["grid"]["top"] >= 78

    res_pie = asyncio.run(
        server.build_echarts_chart(
            chart_type="pie",
            title="占比",
            subtitle="口径说明",
            data=rows,
        )
    )
    opt_pie = res_pie["echarts_option"]
    assert "toolbox" not in opt_pie
    assert opt_pie["series"][0]["center"] == ["50%", "56%"]
    assert "borderColor" not in opt_pie["series"][0]["itemStyle"]


def test_json_string_args_coerced_without_validation_error() -> None:
    json_data = json.dumps(
        [
            {"人员": "蒋真", "投资余额(亿元)": 12.5, "笔数": 4},
            {"人员": "张伟", "投资余额(亿元)": 8.3, "笔数": 2},
        ],
        ensure_ascii=False,
    )
    json_y_fields = json.dumps(["投资余额(亿元)", "笔数"], ensure_ascii=False)
    json_series_types = json.dumps({"投资余额(亿元)": "bar", "笔数": "line"}, ensure_ascii=False)

    # 1. 直接函数调用
    res = asyncio.run(
        server.build_echarts_chart(
            chart_type="combo",
            title="JSON字符串入参测试",
            data=json_data,  # type: ignore[arg-type]
            y_fields=json_y_fields,  # type: ignore[arg-type]
            series_types=json_series_types,  # type: ignore[arg-type]
        )
    )
    assert res["success"] is True
    assert res["echarts_option"]["series"][0]["type"] == "bar"
    assert res["echarts_option"]["series"][1]["type"] == "line"

    res_hist = asyncio.run(
        server.build_histogram(
            title="直方图JSON字符串入参",
            values="[10, 20, 30, 40, 50]",  # type: ignore[arg-type]
        )
    )
    assert res_hist["success"] is True

    # 2. 经 FastMCP tool 校验器调用（验证 BeforeValidator 拦截 ValidationError）
    mcp_res = asyncio.run(
        server.mcp.call_tool(
            "build_echarts_chart",
            {
                "chart_type": "combo",
                "title": "MCP校验层JSON字符串测试",
                "data": json_data,
                "y_fields": json_y_fields,
                "series_types": json_series_types,
            },
        )
    )
    assert "MCP校验层JSON字符串测试" in str(mcp_res)
