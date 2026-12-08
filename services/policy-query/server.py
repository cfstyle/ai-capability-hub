# -*- coding: utf-8 -*-
"""全行制度与职责查询 MCP 服务入口（ACH 标准 Streamable HTTP + /healthz）。"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from starlette.requests import Request
from starlette.responses import JSONResponse

from store import PolicyRepository

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
LOG = logging.getLogger("policy_query.server")

mcp = FastMCP(
    name="policy-query",
    instructions=(
        "全行内部制度、部门职责、红线禁止事项与外规引用只读查询服务。"
        "支持按部门（自动走全行 59 组标准部门别名归一化）、按周期/交付物、按具体事项反查归口牵头部门、"
        "以及按外部监管规则反查受影响的本行内部制度。回答时务必附带依据制度名称、文号与具体条款位置。"
    ),
)

_repo = PolicyRepository()


def _get_hub_user_id() -> str:
    try:
        headers = get_http_headers() or {}
        uid = headers.get("x-hub-user-id") or headers.get("X-Hub-User-Id")
        if uid and str(uid).strip():
            return str(uid).strip()
    except Exception:
        pass
    return "anonymous"


def _dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _handle_error(exc: Exception) -> str:
    LOG.warning("tool_error user=%s err=%s", _get_hub_user_id(), str(exc))
    return _dumps({"success": False, "error": str(exc), "error_code": type(exc).__name__})


@mcp.resource("policy://catalog/overview")
def resource_catalog_overview() -> str:
    """当前已加载全行制度库的数据源、制度总数、职责/禁止/外规条数与高频部门概览。"""
    return _dumps(_repo.overview())


@mcp.tool()
def search_policies(
    keyword: str = "",
    doc_no: str = "",
    department: str = "",
    limit: int = 20,
    offset: int = 0,
) -> str:
    """按关键词、发文文号或归属/涉及部门检索全行制度清单，返回制度名称、文号、发布日期与条款条数统计。

    Args:
        keyword: 可选制度名称或主题关键词（支持空格分隔多词同时匹配）。
        doc_no: 可选发文文号关键词（如 皋农商银〔2024〕194号 或 2026〕153）。
        department: 可选归属或涉及部门（自动走标准部门别名归一化，如 科技部 -> 信息科技部）。
        limit: 分页返回上限（1~100，默认 20）。
        offset: 分页偏移量（默认 0）。
    """
    LOG.info("search_policies user=%s kw=%s dept=%s", _get_hub_user_id(), keyword[:32], department)
    try:
        return _dumps(_repo.search_policies(keyword=keyword, doc_no=doc_no, department=department, limit=limit, offset=offset))
    except Exception as exc:
        return _handle_error(exc)


@mcp.tool()
def get_policy_detail(
    policy_key: str,
    record_type: str = "",
    risk_level: str = "",
    department: str = "",
    limit: int = 40,
    offset: int = 0,
) -> str:
    """查看单份制度的元数据、涉及部门分布及明细条款（含条款位置与原文核心证据）。

    Args:
        policy_key: 制度名称、文号或 search_policies 返回的 policy_id。
        record_type: 可选过滤记录类型：职责 / 禁止 / 外规。
        risk_level: 可选过滤风险级别：高 / 中 / 低。
        department: 可选过滤特定部门（支持别名自动归一化）。
        limit: 分页返回上限（默认 40）。
        offset: 分页偏移量（默认 0）。
    """
    LOG.info("get_policy_detail user=%s key=%s type=%s", _get_hub_user_id(), policy_key[:40], record_type)
    try:
        return _dumps(
            _repo.get_policy_detail(
                policy_key=policy_key,
                record_type=record_type,
                risk_level=risk_level,
                department=department,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error(exc)


@mcp.tool()
def query_department_duties(
    department: str,
    record_type: str = "",
    responsibility_type: str = "",
    risk_level: str = "",
    keyword: str = "",
    include_generic_subjects: bool = False,
    limit: int = 40,
    offset: int = 0,
) -> str:
    """按部门名称（自动走全行 59 组标准部门别名归一化）查询合规职责与红线禁止清单。

    Args:
        department: 部门名称或常见简称（如 信息科技部/科技部、法律合规部/合规管理部、业务管理部/普惠金融部、营业部等）。
        record_type: 可选：职责 或 禁止（留空同时返回两类，高风险优先排序）。
        responsibility_type: 可选：牵头 / 配合（自动兼容口头「协办」） / 独立。
        risk_level: 可选：高 / 中 / 低。
        keyword: 可选职责内容或制度关键词。
        include_generic_subjects: 是否同时展开共性泛指主体（如总行部门附带「全行各部室/各支行」「各业务部门」；支行附带「经办机构」「营业网点」），默认 false。
        limit: 分页上限（默认 40）。
        offset: 分页偏移量（默认 0）。
    """
    LOG.info("query_department_duties user=%s dept=%s generic=%s", _get_hub_user_id(), department, include_generic_subjects)
    try:
        return _dumps(
            _repo.query_department_duties(
                department=department,
                record_type=record_type,
                responsibility_type=responsibility_type,
                risk_level=risk_level,
                keyword=keyword,
                include_generic_subjects=include_generic_subjects,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error(exc)


@mcp.tool()
def query_periodic_deliverables(
    period: str = "all",
    department: str = "",
    keyword: str = "",
    include_generic_subjects: bool = True,
    limit: int = 40,
    offset: int = 0,
) -> str:
    """按周期（月度/季度/半年度/年度/定期）与部门检索制度中规定的定期动作与交付物督办清单。

    Args:
        period: 周期筛选：all（全部定期）/ monthly（月度）/ quarterly（季度）/ semiannual（半年度）/ annual（年度）/ periodic（定期/其他）。
        department: 可选部门名称（支持别名归一化）。
        keyword: 可选业务关键词（如 评估、报送、演练、自查）。
        include_generic_subjects: 查具体部门时是否同时纳入全行共性定期规定（默认 true）。
        limit: 分页上限（默认 40）。
        offset: 分页偏移量（默认 0）。
    """
    LOG.info("query_periodic_deliverables user=%s period=%s dept=%s", _get_hub_user_id(), period, department)
    try:
        return _dumps(
            _repo.query_periodic_deliverables(
                period=period,
                department=department,
                keyword=keyword,
                include_generic_subjects=include_generic_subjects,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error(exc)


@mcp.tool()
def find_duty_owner(topic: str, limit: int = 30) -> str:
    """输入具体业务或合规工作事项关键词，跨全行制度反查牵头部门、配合部门、独立履职主体、禁止红线及依据条款原文。

    Args:
        topic: 具体事项关键词（支持空格分隔多词，如 "反宣币 上缴"、"信息科技 风险评估"、"农机贷 推广"）。
        limit: 返回依据条款条数上限（默认 30）。
    """
    LOG.info("find_duty_owner user=%s topic=%s", _get_hub_user_id(), topic[:40])
    try:
        return _dumps(_repo.find_duty_owner(topic=topic, limit=limit))
    except Exception as exc:
        return _handle_error(exc)


@mcp.tool()
def query_external_regulations(
    regulation_keyword: str = "",
    regulation_scope: str = "",
    limit: int = 40,
    offset: int = 0,
) -> str:
    """输入外部监管规则、上级制度或本行内规名称关键词，反查本行受影响的内部制度清单与具体引用条款。

    Args:
        regulation_keyword: 外规或上级文件名称关键词（如 "商业银行信息科技风险管理指引"、"省联社"）。
        regulation_scope: 可选分类筛选：外部监管规则 / 上级或系统制度 / 本行内规。
        limit: 分页上限（默认 40）。
        offset: 分页偏移量（默认 0）。
    """
    LOG.info("query_external_regulations user=%s kw=%s scope=%s", _get_hub_user_id(), regulation_keyword[:40], regulation_scope)
    try:
        return _dumps(
            _repo.query_external_regulations(
                regulation_keyword=regulation_keyword,
                regulation_scope=regulation_scope,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as exc:
        return _handle_error(exc)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    ov = _repo.overview()
    return JSONResponse({
        "status": "ok",
        "service_id": "policy-query",
        "version": "1.0.0",
        "mock_mode": _repo.mock_mode,
        "source_mode": _repo.source_mode,
        "active_source": ov["active_source"],
        "policy_count": ov["policy_count"],
        "record_count": ov["record_count"],
    })


def main() -> None:
    host = os.getenv("MCP_HOST", "0.0.0.0")
    port = int(os.getenv("MCP_PORT", os.getenv("PORT", "8000")))
    mcp.run(transport="streamable-http", host=host, port=port)


if __name__ == "__main__":
    main()
