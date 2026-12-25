"""office-doc v1.0.0 单元测试（覆盖 5 个核心工具与生成->回读闭环）。"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
from pathlib import Path

import pytest

_SERVER_PATH = Path(__file__).resolve().parents[1] / "server.py"
_SPEC = importlib.util.spec_from_file_location("office_doc_server", _SERVER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(server)


@pytest.fixture()
def artifacts_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HUB_ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.setenv("HUB_PUBLIC_ARTIFACTS_URL", "http://hub.test/mcp-artifacts")
    return tmp_path


def test_transform_excel_data_filter_group_agg_and_export(artifacts_env: Path) -> None:
    md = """
    | 片区 | 支行 | 存款 | 贷款 |
    | --- | --- | --- | --- |
    | 城南 | 如城支行 | 100 | 80 |
    | 城南 | 东陈支行 | 200 | 120 |
    | 城北 | 丁堰支行 | 50 | 40 |
    | 城北 | 白蒲支行 | 150 | 90 |
    """
    res = asyncio.run(
        server.transform_excel_data(
            table_text=md,
            filters=[{"field": "存款", "op": ">=", "value": 80}],
            group_by=["片区"],
            aggregations=[
                {"field": "存款", "func": "sum", "alias": "存款合计"},
                {"field": "贷款", "func": "avg", "alias": "贷款均值"},
                {"field": "支行", "func": "count", "alias": "支行数"},
            ],
            sort_by={"field": "存款合计", "order": "desc"},
            export_excel=True,
            filename="片区汇总",
        )
    )
    assert res["success"] is True
    assert res["input_rows"] == 4
    assert res["filtered_rows"] == 3
    assert res["output_rows"] == 2
    assert res["rows"][0] == {"片区": "城南", "存款合计": 300, "贷款均值": 100, "支行数": 2}
    assert res["rows"][1] == {"片区": "城北", "存款合计": 150, "贷款均值": 90, "支行数": 1}
    assert res["download_url"].startswith("http://hub.test/mcp-artifacts/")
    assert (artifacts_env / res["artifact_id"] / res["filename"]).is_file()


def test_generate_and_read_excel_workbook(artifacts_env: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    res = asyncio.run(
        server.generate_excel_workbook(
            sheets=[
                {
                    "name": "经营指标",
                    "headers": ["支行", "余额", "占比"],
                    "rows": [["如城", 120.5, 0.6], ["东陈", 80.3, 0.4]],
                    "summary_row": True,
                    "number_formats": {"占比": "0.0%"},
                }
            ],
            filename="经营报表",
        )
    )
    assert res["success"] is True
    xlsx_path = artifacts_env / res["artifact_id"] / res["filename"]
    assert xlsx_path.is_file()

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    ws = wb["经营指标"]
    assert ws["B4"].value == "=SUM(B2:B3)"
    wb.close()

    read_res = asyncio.run(
        server.read_office_document(
            filename=res["filename"],
            file_path=str(xlsx_path),
        )
    )
    assert read_res["success"] is True
    assert "如城" in read_res["content"]


def test_generate_and_read_word_doc(artifacts_env: Path) -> None:
    pytest.importorskip("docx")
    res = asyncio.run(
        server.generate_word_doc(
            title="2026年Q4经营分析报告",
            subtitle="信息科技部 · 2026年12月",
            header_text="内部资料",
            footer_text="如皋农商银行",
            sections=[
                {
                    "heading": "一、核心结论",
                    "level": 1,
                    "paragraphs": ["全行存款规模稳步增长，资产质量保持稳定。"],
                    "bullets": ["零售存款同比增长 8.2%", "线上渠道占比提升至 72%"],
                    "table": {"headers": ["指标", "数值"], "rows": [["不良率", "0.89%"], ["拨备覆盖率", "320%"]]},
                }
            ],
        )
    )
    assert res["success"] is True
    docx_path = artifacts_env / res["artifact_id"] / res["filename"]
    assert docx_path.is_file()

    b64 = base64.b64encode(docx_path.read_bytes()).decode("ascii")
    read_res = asyncio.run(server.read_office_document(filename=res["filename"], file_base64=b64))
    assert read_res["success"] is True
    assert "一、核心结论" in read_res["content"]
    assert "0.89%" in read_res["content"]


def test_generate_and_read_ppt_deck(artifacts_env: Path) -> None:
    pytest.importorskip("pptx")
    res = asyncio.run(
        server.generate_ppt_deck(
            title="OneChat 阶段汇报",
            subtitle="全行 AI 赋能工作台",
            author="信息科技部",
            theme="bank_blue",
            slides=[
                {"layout": "kpi", "title": "核心成效", "kpis": [{"label": "日活", "value": "1,280", "note": "环比+25%"}], "notes": "强调全员推广进度"},
                {"layout": "bullets", "title": "下一步计划", "points": ["上线 RAG 知识库", "推广办公文档工具"]},
                {"layout": "table", "title": "进度表", "table": {"headers": ["阶段", "状态"], "rows": [["P0", "已完成"], ["P1", "进行中"]]}},
            ],
        )
    )
    assert res["success"] is True
    assert res["slides_count"] == 5
    pptx_path = artifacts_env / res["artifact_id"] / res["filename"]
    assert pptx_path.is_file()

    read_res = asyncio.run(server.read_office_document(filename=res["filename"], file_path=str(pptx_path)))
    assert read_res["success"] is True
    assert "强调全员推广进度" in read_res["content"]
    assert "1,280" in read_res["content"]


def test_read_office_document_rejects_untrusted_path(artifacts_env: Path) -> None:
    res = asyncio.run(server.read_office_document(filename="secret.pdf", file_path="/etc/passwd"))
    assert res["success"] is False
    assert res["error_code"] == "PATH_FORBIDDEN"
