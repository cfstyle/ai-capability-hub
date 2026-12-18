# -*- coding: utf-8 -*-
"""
星环 DAAS 口径血缘与只读查询共享引擎 (daas-query v2.3.0)
架构模式：共享引擎 (engine.py) + 策略规则 (policy.py + rules/*.json) + 极薄入口 (server.py)；
通过 httpx.AsyncClient(trust_env=False) 转发至 sp-manager-backend 的 9 个内部只读 MCP 桥接接口。
协议: FastMCP + streamable-http, GET /healthz
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sys
import time
from typing import Any
from urllib.parse import quote

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from fastmcp import Context, FastMCP

from policy import (
    UserContext,
    annotate_restricted_tables,
    apply_presentation_policy,
    build_policy_refusal,
    desensitize_rows,
    extract_sql_tables,
    is_datasource_allowed,
    is_explore_sql,
    is_table_allowed,
    load_policy,
    resolve_user_context,
)

SERVICE_VERSION = "2.3.3"
MCP_SERVICE_VERSION = os.getenv("MCP_SERVICE_VERSION", "").strip() or SERVICE_VERSION
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "daas-query")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(MCP_SERVICE_NAME)

STANDARD_ERROR_CODES = {
    "INVALID_CREDENTIALS",
    "READONLY_VIOLATION",
    "DOWNSTREAM_UNAVAILABLE",
    "NOT_FOUND",
}

# 允许单元测试注入自定义 httpx.AsyncBaseTransport（生产默认 None）
_CUSTOM_HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None
_BIZ_GUARD: Any = None


def register_biz_guard(guard: Any) -> None:
    """注册 business 模式安全守卫（供 daas-biz 启动时挂载）。"""
    global _BIZ_GUARD
    _BIZ_GUARD = guard


def clear_biz_guard() -> None:
    """清空 business 模式安全守卫（供测试隔离重置）。"""
    global _BIZ_GUARD
    _BIZ_GUARD = None


def get_biz_guard() -> Any:
    return _BIZ_GUARD


def _get_custom_http_transport() -> httpx.AsyncBaseTransport | None:
    if _CUSTOM_HTTP_TRANSPORT is not None:
        return _CUSTOM_HTTP_TRANSPORT
    for mod_name in ("server", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is not None and mod is not sys.modules.get(__name__):
            transport = getattr(mod, "_CUSTOM_HTTP_TRANSPORT", None)
            if transport is not None:
                return transport
    return None


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Any, default: int, minimum: int = 1, maximum: int = 300) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _get_settings() -> dict[str, Any]:
    base_url = os.getenv("SP_MANAGER_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    prefix = os.getenv("SP_MANAGER_API_PREFIX", "/api/mcp").strip()
    if not prefix:
        prefix = "/api/mcp"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/")
    return {
        "base_url": base_url,
        "api_prefix": prefix,
        "api_key": os.getenv("SP_MANAGER_API_KEY", "").strip(),
        "timeout_seconds": _parse_int(os.getenv("SP_MANAGER_TIMEOUT_SECONDS"), 35, minimum=3, maximum=300),
        "mock_mode": _parse_bool(os.getenv("MOCK_MODE"), False),
    }


def _extract_user_id(ctx: Context | None) -> str:
    """仅从 ACH 网关透传的 X-Hub-User-Id 请求头提取操作工号，绝不读取原始 Authorization。"""
    if ctx is None:
        return "local-test"
    try:
        req_ctx = getattr(ctx, "request_context", None)
        request = getattr(req_ctx, "request", None)
        headers = getattr(request, "headers", None)
        if headers:
            uid = headers.get("x-hub-user-id") or headers.get("X-Hub-User-Id")
            if uid and str(uid).strip():
                return str(uid).strip()
    except Exception:
        pass
    return "unknown"


def _extract_user_context_header(ctx: Context | None) -> UserContext | None:
    """解码 ACH 网关透传的 X-Hub-User-Context (base64:<json>)，绝不宽松放行。"""
    if ctx is None:
        return None
    try:
        req_ctx = getattr(ctx, "request_context", None)
        request = getattr(req_ctx, "request", None)
        headers = getattr(request, "headers", None)
        if not headers:
            return None
        raw_hdr = ""
        if hasattr(headers, "items"):
            for hk, hv in headers.items():
                if str(hk).strip().lower() == "x-hub-user-context":
                    raw_hdr = str(hv or "").strip()
                    break
        if not raw_hdr:
            raw_hdr = str(headers.get("x-hub-user-context") or headers.get("X-Hub-User-Context") or "").strip()
        if not raw_hdr:
            return None
        if raw_hdr.lower().startswith("base64:"):
            raw_hdr = raw_hdr[7:].strip()
        decoded = base64.b64decode(raw_hdr).decode("utf-8")
        raw = json.loads(decoded)
        if not isinstance(raw, dict):
            return None

        user_id = str(raw.get("user_id") or "").strip()
        dept_code = str(raw.get("dept_code") or "").strip()
        dept_name = str(raw.get("dept_name") or "").strip()
        name = str(raw.get("name") or "").strip()
        role = str(raw.get("role") or "").strip()
        raw_sec = raw.get("seclevel")
        seclevel = "" if raw_sec is None else str(raw_sec).strip()
        is_active = raw.get("is_active") is True
        return UserContext(
            user_id=user_id,
            name=name,
            org_code=dept_code,
            org_name=dept_name,
            dept_name=dept_name,
            role=role,
            dept_code=dept_code,
            seclevel=seclevel,
            is_active=is_active,
        )
    except Exception:
        return None


def _require_business_context(ctx: Context | None, policy: Any) -> tuple[Any, UserContext | None, dict[str, Any] | None]:
    """在 business 模式下执行第 0 层 Fail-Closed 身份与守卫就绪校验。"""
    if getattr(policy, "audience_mode", "") != "business":
        return None, None, None
    guard = get_biz_guard()
    if guard is None:
        return None, None, build_policy_refusal([], "daas-biz 安全策略守卫未初始化，拒绝访问")
    load_err = guard.ensure_loaded_or_error() if hasattr(guard, "ensure_loaded_or_error") else None
    if load_err:
        return guard, None, build_policy_refusal([], load_err)
    uctx = _extract_user_context_header(ctx)
    if uctx is None or not uctx.user_id or uctx.user_id.lower() in {"guest", "unknown", "local-test"}:
        return guard, None, _error_payload(
            "INVALID_CREDENTIALS",
            "缺少有效的员工身份上下文（X-Hub-User-Context），business 模式拒绝未认证或匿名访问。",
        )
    if uctx.is_active is not True:
        return guard, None, _error_payload(
            "INVALID_CREDENTIALS",
            f"员工 '{uctx.user_id}' 账号非激活状态，business 模式拒绝访问。",
        )
    return guard, uctx, None


def _error_payload(error_code: str, message: str) -> dict[str, Any]:
    code = error_code if error_code in STANDARD_ERROR_CODES else "DOWNSTREAM_UNAVAILABLE"
    return {"ok": False, "error_code": code, "message": message}


def _normalize_http_error(status_code: int, body: Any) -> dict[str, Any]:
    """将 sp-manager 返回的 HTTP 状态码和 JSON 体映射为 ACH 标准错误协议。"""
    if isinstance(body, dict):
        raw_code = str(body.get("error_code", "")).strip()
        raw_msg = str(body.get("message") or body.get("detail") or "").strip()
        if raw_code in STANDARD_ERROR_CODES and raw_msg:
            return {"ok": False, "error_code": raw_code, "message": raw_msg}
        if status_code in (401, 403):
            return _error_payload(
                "INVALID_CREDENTIALS",
                raw_msg or "sp-manager 内部鉴权失败，请检查 SP_MANAGER_API_KEY 与后端 MCP_BRIDGE_ENABLED 配置。",
            )
        if status_code == 404:
            return _error_payload("NOT_FOUND", raw_msg or "未在 sp-manager 中找到目标资源或桥接路由。")
        if status_code in (400, 422):
            return _error_payload("READONLY_VIOLATION", raw_msg or "请求参数或 SQL 未通过 sp-manager 安全校验。")
        return _error_payload(
            "DOWNSTREAM_UNAVAILABLE",
            raw_msg or f"sp-manager 返回异常状态码 HTTP {status_code}。",
        )

    if status_code in (401, 403):
        return _error_payload(
            "INVALID_CREDENTIALS",
            "sp-manager 拒绝访问（HTTP 401/403），请检查 SP_MANAGER_API_KEY 配置。",
        )
    if status_code == 404:
        return _error_payload("NOT_FOUND", "目标资源或 sp-manager MCP 桥接路径不存在（HTTP 404）。")
    if status_code in (400, 422):
        return _error_payload("READONLY_VIOLATION", f"请求被 sp-manager 拒绝（HTTP {status_code}）。")
    return _error_payload("DOWNSTREAM_UNAVAILABLE", f"sp-manager 服务返回异常状态码 HTTP {status_code}。")


async def _call_sp_manager(
    method: str,
    rel_path: str,
    *,
    ctx: Context | None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    tool_name: str,
    audit_hint: str = "",
) -> dict[str, Any]:
    """统一转发请求至 sp-manager 内部只读桥接接口（强制 trust_env=False 禁用代理）。"""
    settings = _get_settings()
    user_id = _extract_user_id(ctx)

    if not settings["base_url"]:
        return _error_payload("INVALID_CREDENTIALS", "未配置环境变量 SP_MANAGER_BASE_URL。")
    if not settings["api_key"]:
        return _error_payload(
            "INVALID_CREDENTIALS",
            "未配置环境变量 SP_MANAGER_API_KEY，无法调用 sp-manager 内部桥接接口（或开启 MOCK_MODE 联调）。",
        )

    clean_rel = rel_path if rel_path.startswith("/") else "/" + rel_path
    url = f"{settings['base_url']}{settings['api_prefix']}{clean_rel}"

    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    clean_body = {k: v for k, v in (json_body or {}).items() if v is not None} if json_body is not None else None

    headers = {
        "Accept": "application/json",
        "X-Internal-Api-Key": settings["api_key"],
        "X-Hub-User-Id": user_id,
    }
    if extra_headers:
        for hk, hv in extra_headers.items():
            if hk and hv is not None and hk.lower() not in {"authorization", "x-internal-api-key", "x-hub-user-id"}:
                headers[hk] = str(hv)

    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(settings["timeout_seconds"]),
        "trust_env": False,
    }
    custom_transport = _get_custom_http_transport()
    if custom_transport is not None:
        client_kwargs["transport"] = custom_transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.request(
                method=method.upper(),
                url=url,
                params=clean_params or None,
                json=clean_body,
                headers=headers,
            )
    except httpx.TimeoutException:
        logger.warning("audit tool=%s user_id=%s hint=%s error=TIMEOUT", tool_name, user_id, audit_hint)
        return _error_payload(
            "DOWNSTREAM_UNAVAILABLE",
            f"调用 sp-manager 接口超时（超过 {settings['timeout_seconds']} 秒），请缩小查询范围或稍后重试。",
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "audit tool=%s user_id=%s hint=%s error=%s",
            tool_name,
            user_id,
            audit_hint,
            exc.__class__.__name__,
        )
        return _error_payload(
            "DOWNSTREAM_UNAVAILABLE",
            f"无法连接 sp-manager 后端服务（{exc.__class__.__name__}），请检查内网连通性与 SP_MANAGER_BASE_URL。",
        )

    parsed_body: Any = None
    try:
        parsed_body = resp.json()
    except ValueError:
        parsed_body = None

    if resp.status_code >= 400:
        err = _normalize_http_error(resp.status_code, parsed_body)
        logger.warning(
            "audit tool=%s user_id=%s hint=%s status=%s error=%s",
            tool_name,
            user_id,
            audit_hint,
            resp.status_code,
            err["error_code"],
        )
        return err

    if not isinstance(parsed_body, dict):
        logger.warning("audit tool=%s user_id=%s hint=%s error=INVALID_JSON", tool_name, user_id, audit_hint)
        return _error_payload("DOWNSTREAM_UNAVAILABLE", "sp-manager 返回了非 JSON 格式响应。")

    if parsed_body.get("ok") is False:
        err = _normalize_http_error(resp.status_code, parsed_body)
        logger.warning(
            "audit tool=%s user_id=%s hint=%s error=%s",
            tool_name,
            user_id,
            audit_hint,
            err["error_code"],
        )
        return err

    logger.info("audit tool=%s user_id=%s hint=%s ok=true", tool_name, user_id, audit_hint)
    return parsed_body


# ---------------------------------------------------------------------------
# MOCK_MODE 内置演示数据（零外部依赖，便于 DSH + echarts-viz 全链路演练）
# ---------------------------------------------------------------------------


def _mock_search_sp_catalog(keyword: str, limit: int) -> dict[str, Any]:
    kw = (keyword or "").strip().lower()
    catalog = [
        {
            "procedure_id": 1001,
            "database_name": "dw_mart",
            "procedure_name": "P_RPT_BRANCH_DEPOSIT_LOAN",
            "is_active": True,
            "latest_version": 12,
            "updated_at": "2026-11-28T09:15:00+08:00",
            "biz_name": "各支行存贷款余额及不良率日报统计",
            "metric_rules": "按日终快照汇总各营业网点人民币存款余额、贷款余额及不良率（剔除同业与内部往来户，单位：亿元）。",
            "keywords": ["存贷款", "存款余额", "贷款余额", "不良率", "支行排名", "业绩"],
            "write_tables": ["dw_mart.rpt_branch_deposit_loan"],
            "owners": ["chenfei"],
            "match_reasons": ["biz_name", "keywords"],
        },
        {
            "procedure_id": 1002,
            "database_name": "dw_mart",
            "procedure_name": "P_RPT_INCLUSIVE_LOAN_TWO_INC",
            "is_active": True,
            "latest_version": 8,
            "updated_at": "2026-11-25T16:40:00+08:00",
            "biz_name": "普惠小微两增口径贷款行业与支行汇总",
            "metric_rules": "单户授信总额 1000 万元以下（含）小微企业及个体工商户贷款，排除贴现及表外垫款。",
            "keywords": ["普惠小微", "两增口径", "行业分布", "小微贷款"],
            "write_tables": ["dw_mart.rpt_inclusive_loan_dist"],
            "owners": ["chenfei"],
            "match_reasons": ["biz_name", "write_tables"],
        },
    ]
    matched = [
        item
        for item in catalog
        if not kw
        or kw in item["procedure_name"].lower()
        or kw in item["biz_name"].lower()
        or kw in item["metric_rules"].lower()
        or any(kw in k.lower() for k in item["keywords"])
        or any(kw in t.lower() for t in item["write_tables"])
    ]
    if not matched:
        matched = catalog
    return {"ok": True, "count": len(matched[:limit]), "items": matched[:limit]}


def _mock_trace_sp_lineage(target: str, direction: str, depth: int) -> dict[str, Any]:
    return {
        "ok": True,
        "target": target,
        "direction": direction,
        "depth": depth,
        "nodes": [
            {"id": "ods.core_acct_bal_d", "type": "table", "label": "ods.core_acct_bal_d", "is_active": True},
            {
                "id": "dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN",
                "type": "procedure",
                "label": "dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN",
                "is_active": True,
            },
            {
                "id": "dw_mart.rpt_branch_deposit_loan",
                "type": "table",
                "label": "dw_mart.rpt_branch_deposit_loan",
                "is_active": True,
            },
        ],
        "edges": [
            {
                "source": "ods.core_acct_bal_d",
                "target": "dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN",
                "edge_type": "read",
                "procedure_name": "P_RPT_BRANCH_DEPOSIT_LOAN",
                "line_number": 24,
                "evidence": "FROM ods.core_acct_bal_d WHERE etl_dt = P_DATE",
            },
            {
                "source": "dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN",
                "target": "dw_mart.rpt_branch_deposit_loan",
                "edge_type": "write",
                "procedure_name": "P_RPT_BRANCH_DEPOSIT_LOAN",
                "line_number": 18,
                "evidence": "INSERT INTO dw_mart.rpt_branch_deposit_loan",
            },
        ],
        "dynamic_sql_warnings": [],
    }


def _mock_get_sp_detail(procedure_name: str, database_name: str | None, include_source: bool) -> dict[str, Any]:
    sample_source = "\n".join(
        [
            "CREATE OR REPLACE PROCEDURE dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN(IN P_DATE VARCHAR(10))",
            "BEGIN",
            "  DELETE FROM dw_mart.rpt_branch_deposit_loan WHERE etl_dt = P_DATE;",
            "  INSERT INTO dw_mart.rpt_branch_deposit_loan",
            "  SELECT etl_dt, org_id, org_name, SUM(dep_bal)/1e8, SUM(loan_bal)/1e8",
            "  FROM ods.core_acct_bal_d",
            "  WHERE etl_dt = P_DATE AND acct_type <> 'INTERBANK'",
            "  GROUP BY etl_dt, org_id, org_name;",
            "END;",
        ]
    )
    return {
        "ok": True,
        "database_name": database_name or "dw_mart",
        "procedure_name": procedure_name,
        "is_active": True,
        "latest_version": 12,
        "dialect": "db2",
        "owners": ["chenfei"],
        "biz_name": "各支行存贷款余额及不良率日报统计",
        "metric_rules": "按日终快照汇总各营业网点存款余额、贷款余额及不良率（剔除同业与保证金内部户，单位：亿元）。",
        "keywords": ["存贷款", "支行排名", "不良率"],
        "diff_summary": "v12 新增排除同业往来科目 INTERBANK，避免存款虚高。",
        "read_tables": ["ods.core_acct_bal_d"],
        "write_tables": ["dw_mart.rpt_branch_deposit_loan"],
        "called_procedures": [],
        "source_code": sample_source if include_source else None,
        "source_truncated": False,
        "source_total_chars": len(sample_source),
    }


def _mock_diagnose_sp_changes(target: str | None, days: int) -> dict[str, Any]:
    diff_text = "\n".join(
        [
            "@@ -6,2 +6,3 @@",
            "-  WHERE etl_dt = P_DATE",
            "+  WHERE etl_dt = P_DATE",
            "+    AND acct_type <> 'INTERBANK'",
        ]
    )
    return {
        "ok": True,
        "target": target or "",
        "days": days,
        "related_procedures_count": 1,
        "changes": [
            {
                "procedure_name": "P_RPT_BRANCH_DEPOSIT_LOAN",
                "database_name": "dw_mart",
                "from_version": 11,
                "to_version": 12,
                "changed_at": "2026-11-28T09:15:00+08:00",
                "operator": "chenfei",
                "change_summary": "口径调整：剔除同业往来户",
                "diff_summary": "在 WHERE 条件中新增 AND acct_type <> 'INTERBANK'，导致部分支行存款口径较前日小幅下调。",
                "diff": diff_text,
                "diff_truncated": False,
            }
        ],
    }


def _mock_daas_datasources() -> dict[str, Any]:
    return {
        "ok": True,
        "count": 1,
        "datasources": [
            {
                "datasource": "demo_daas",
                "default_database": "dw_mart",
                "description": "模拟星环数仓（MOCK_MODE），含支行存贷款与普惠小微行业分布跑批表",
                "table_policy": "lineage_write_and_allowlist",
            }
        ],
    }


def _mock_daas_tables(datasource: str, keyword: str | None) -> dict[str, Any]:
    kw = (keyword or "").strip().lower()
    tables = [
        {
            "table_name": "dw_mart.rpt_branch_deposit_loan",
            "table_type": "table",
            "comment": "各支行存贷款余额及不良率日报统计",
            "producer_procedure": "dw_mart.P_RPT_BRANCH_DEPOSIT_LOAN",
        },
        {
            "table_name": "dw_mart.rpt_inclusive_loan_dist",
            "table_type": "table",
            "comment": "普惠小微两增口径贷款行业分布汇总",
            "producer_procedure": "dw_mart.P_RPT_INCLUSIVE_LOAN_TWO_INC",
        },
    ]
    matched = [t for t in tables if not kw or kw in t["table_name"].lower() or kw in t["comment"].lower()]
    return {"ok": True, "datasource": datasource, "count": len(matched), "truncated": False, "tables": matched}


def _mock_daas_describe(datasource: str, table_name: str) -> dict[str, Any]:
    return {
        "ok": True,
        "datasource": datasource,
        "table_name": table_name,
        "columns": [
            {"name": "etl_dt", "type": "string", "comment": "统计日期", "masked": False},
            {"name": "org_name", "type": "string", "comment": "支行名称", "masked": False},
            {"name": "dep_bal_yi", "type": "double", "comment": "存款余额（亿元）", "masked": False},
            {"name": "loan_bal_yi", "type": "double", "comment": "贷款余额（亿元）", "masked": False},
            {"name": "npl_rate", "type": "double", "comment": "不良率（%）", "masked": False},
            {"name": "cust_mgr_id", "type": "string", "comment": "责任人证件号（脱敏）", "masked": True},
        ],
        "sample_rows": [
            {
                "etl_dt": "2026-11-30",
                "org_name": "营业部",
                "dep_bal_yi": 68.5,
                "loan_bal_yi": 52.3,
                "npl_rate": 0.72,
                "cust_mgr_id": "3206********1234",
            },
            {
                "etl_dt": "2026-11-30",
                "org_name": "长江镇支行",
                "dep_bal_yi": 53.6,
                "loan_bal_yi": 44.1,
                "npl_rate": 0.68,
                "cust_mgr_id": "3206********4567",
            },
        ],
    }


def _mock_daas_query(datasource: str, max_rows: int | None) -> dict[str, Any]:
    rows = [
        {"org_name": "营业部", "dep_bal_yi": 68.5, "loan_bal_yi": 52.3, "npl_rate": 0.72},
        {"org_name": "长江镇支行", "dep_bal_yi": 53.6, "loan_bal_yi": 44.1, "npl_rate": 0.68},
        {"org_name": "城南支行", "dep_bal_yi": 45.2, "loan_bal_yi": 36.8, "npl_rate": 0.85},
        {"org_name": "城北支行", "dep_bal_yi": 41.0, "loan_bal_yi": 31.4, "npl_rate": 0.91},
        {"org_name": "白蒲支行", "dep_bal_yi": 38.9, "loan_bal_yi": 29.7, "npl_rate": 1.05},
    ]
    limit = max(1, int(max_rows)) if max_rows is not None else 100
    sliced = rows[:limit]
    return {
        "ok": True,
        "datasource": datasource,
        "columns": ["org_name", "dep_bal_yi", "loan_bal_yi", "npl_rate"],
        "rows": sliced,
        "row_count": len(sliced),
        "truncated": len(rows) > limit,
        "max_rows_applied": limit,
        "execution_ms": 8.4,
    }


def _mock_search_golden_sql(
    query: str,
    datasource: str,
    audience_mode: str,
    limit: int,
) -> dict[str, Any]:
    kw = (query or "").strip().lower()
    ds_name = datasource or "demo_daas"
    samples = [
        {
            "id": 1,
            "title": "各支行存贷款余额及不良率日报统计（黄金模板）",
            "sql_template": (
                "SELECT org_name, dep_bal_yi, loan_bal_yi, npl_rate "
                "FROM dw_mart.rpt_branch_deposit_loan "
                "WHERE etl_dt = '{{etl_dt}}' "
                "ORDER BY dep_bal_yi DESC"
            ),
            "tables_used": ["dw_mart.rpt_branch_deposit_loan"],
            "caliber_notes": "按日终快照汇总各营业网点人民币存款余额、贷款余额及不良率，剔除同业与内部往来户，单位：亿元。",
            "source_type": "ask_data_archive",
            "table_layer": "rpt",
            "datasource": ds_name,
            "audience_mode": audience_mode,
        },
        {
            "id": 2,
            "title": "普惠小微两增口径贷款行业与支行分布",
            "sql_template": (
                "SELECT industry_name, SUM(loan_bal_yi) AS loan_bal_yi "
                "FROM dw_mart.rpt_inclusive_loan_dist "
                "WHERE etl_dt = '{{etl_dt}}' "
                "GROUP BY industry_name "
                "ORDER BY loan_bal_yi DESC"
            ),
            "tables_used": ["dw_mart.rpt_inclusive_loan_dist"],
            "caliber_notes": "单户授信总额 1000 万元以下（含）小微企业及个体工商户贷款，排除贴现及表外垫款（来源：帆软报表）。",
            "source_type": "finereport",
            "table_layer": "rpt",
            "datasource": ds_name,
            "audience_mode": audience_mode,
        },
    ]
    matched = [
        item
        for item in samples
        if not kw
        or kw in item["title"].lower()
        or kw in item["caliber_notes"].lower()
        or kw in item["sql_template"].lower()
        or any(kw in t.lower() for t in item["tables_used"])
    ]
    if not matched:
        matched = samples
    sliced = matched[:limit]
    return {
        "ok": True,
        "query": query,
        "datasource": datasource,
        "audience_mode": audience_mode,
        "count": len(sliced),
        "items": sliced,
    }


def _emit_query_archive(
    *,
    user_id: str,
    org_code: str,
    audience_mode: str,
    datasource: str,
    user_question: str,
    query_stage: str,
    is_explore_heuristic: bool,
    tables_hit: list[str],
    sql_sha: str,
    row_count: int,
    duration_ms: float,
    status: str,
    mask_applied: bool,
    hit_scope: str | None = None,
    raw_sql: str | None = None,
    rewritten_sql: str | None = None,
    denial_reason: str | None = None,
) -> None:
    record = {
        "user_id": user_id,
        "org_code": org_code,
        "audience_mode": audience_mode,
        "datasource": datasource,
        "user_question": user_question,
        "query_stage": query_stage,
        "is_explore_heuristic": is_explore_heuristic,
        "tables_hit": tables_hit,
        "sql_sha": sql_sha,
        "row_count": row_count,
        "duration_ms": duration_ms,
        "status": status,
        "mask_applied": mask_applied,
    }
    if hit_scope is not None:
        record["hit_scope"] = hit_scope
    if raw_sql is not None:
        record["raw_sql"] = raw_sql
    if rewritten_sql is not None:
        record["rewritten_sql"] = rewritten_sql
    if denial_reason is not None:
        record["denial_reason"] = denial_reason
    logger.info("[QUERY_ARCHIVE] %s", json.dumps(record, ensure_ascii=False))


# ---------------------------------------------------------------------------
# FastMCP 服务定义与 9 个 L1 只读工具
# ---------------------------------------------------------------------------

mcp = FastMCP(name=MCP_SERVICE_NAME)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    settings = _get_settings()
    policy = load_policy()
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "service": MCP_SERVICE_NAME,
            "version": os.getenv("MCP_SERVICE_VERSION", "").strip() or SERVICE_VERSION,
            "mode": "mock" if settings["mock_mode"] else "proxy",
            "bridge_configured": bool(settings["base_url"] and settings["api_key"]),
            "api_prefix": settings["api_prefix"],
            "audience_mode": policy.audience_mode,
            "mask_enabled": policy.mask_enabled,
            "max_rows_cap": policy.max_rows_cap,
        },
    )


def _filter_golden_sql_items_by_datasource(payload: dict[str, Any], policy: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not getattr(policy, "allowed_datasources", ()):
        return payload
    items = payload.get("items")
    if not isinstance(items, list):
        return payload
    filtered: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            ds = str(item.get("datasource") or "").strip()
            if ds and not is_datasource_allowed(ds, policy):
                continue
        filtered.append(item)
    out = dict(payload)
    out["items"] = filtered
    out["count"] = len(filtered)
    return out


def _filter_golden_sql_items_by_tables(payload: dict[str, Any], table_checker: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or table_checker is None:
        return payload
    items = payload.get("items")
    if not isinstance(items, list):
        return payload
    filtered: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        tables_used = item.get("tables_used") or []
        if isinstance(tables_used, list) and any(
            isinstance(tbl, str) and tbl.strip() and not table_checker(tbl.strip())
            for tbl in tables_used
        ):
            continue
        sql_tpl = item.get("sql_template")
        if isinstance(sql_tpl, str) and sql_tpl.strip():
            # 若模板 SQL 可解析出物理表且任一表未授权，同样过滤
            tpl_tables = extract_sql_tables(sql_tpl)
            if any(not table_checker(tbl) for tbl in tpl_tables):
                continue
        filtered.append(item)
    out = dict(payload)
    out["items"] = filtered
    out["count"] = len(filtered)
    return out


@mcp.tool()
async def search_golden_sql(
    query: str,
    datasource: str = "",
    limit: int = 5,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    检索已验证的黄金 SQL 经验库与业务统计口径（来源含历史问数沉淀与帆软报表）。

    使用指引：查数前优先调用本工具检索已验证的黄金 SQL 与业务口径（来源含历史问数沉淀与帆软报表），
    若命中高相关模板可直接基于其表名与口径微调条件后执行，避免盲目多轮探查。
    触发关键词：黄金 SQL、历史问数、帆软口径、常用模板、参考 SQL。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return _error_payload("READONLY_VIOLATION", "参数 query 不能为空。")

    clean_ds = (datasource or "").strip()
    safe_limit = _parse_int(limit, 5, minimum=1, maximum=10)
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err

    if clean_ds:
        ds_ok = (
            guard.is_datasource_allowed(clean_ds, biz_uctx)
            if guard is not None
            else is_datasource_allowed(clean_ds, policy)
        )
        if not ds_ok:
            return build_policy_refusal([], f"数据源 '{clean_ds}' 不在当前允许访问的数据源白名单中")

    table_checker = guard.make_table_checker(biz_uctx) if guard is not None else None

    if _get_settings()["mock_mode"]:
        res = _mock_search_golden_sql(clean_q, clean_ds, policy.audience_mode, safe_limit)
        res = _filter_golden_sql_items_by_datasource(res, policy)
        if guard is not None:
            res = _filter_golden_sql_items_by_tables(res, table_checker)
        return apply_presentation_policy(
            annotate_restricted_tables(res, policy, table_checker=table_checker),
            policy,
        )

    res = await _call_sp_manager(
        "GET",
        "/golden-sqls/search/",
        ctx=ctx,
        params={
            "q": clean_q,
            "datasource": clean_ds,
            "audience_mode": policy.audience_mode,
            "limit": safe_limit,
        },
        tool_name="search_golden_sql",
        audit_hint=f"q={clean_q[:32]},mode={policy.audience_mode}",
    )
    if res.get("ok") is False:
        if res.get("error_code") in {"NOT_FOUND", "DOWNSTREAM_UNAVAILABLE"}:
            logger.info(
                "search_golden_sql degraded cleanly due to %s (q=%s)",
                res.get("error_code"),
                clean_q[:32],
            )
            degraded = {
                "ok": True,
                "degraded": True,
                "query": clean_q,
                "datasource": clean_ds,
                "audience_mode": policy.audience_mode,
                "count": 0,
                "items": [],
                "message": "黄金 SQL 经验库接口暂未启用或暂不可用，已自动降级跳过，请继续使用 search_sp_catalog 或 list_tables 检索口径与跑批表。",
            }
            return apply_presentation_policy(degraded, policy)
        return res

    res = _filter_golden_sql_items_by_datasource(res, policy)
    if guard is not None:
        res = _filter_golden_sql_items_by_tables(res, table_checker)
    return apply_presentation_policy(
        annotate_restricted_tables(res, policy, table_checker=table_checker),
        policy,
    )


@mcp.tool()
async def search_sp_catalog(
    keyword: str,
    database_name: str | None = None,
    active_only: bool = True,
    limit: int = 15,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    按中文业务词、指标名、跑批表名或存储过程名检索星环口径库与产出表。

    适用场景：星环数仓查数前定位现成跑批表与指标统计口径。
    触发关键词：星环口径、指标口径、跑批表、存储过程、DAAS 查数。
    工具优先级：查询星环数仓指标口径或找跑批表时**优先调用本工具**，不要用本地搜索或猜测表名。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    kw = (keyword or "").strip()
    if not kw:
        return _error_payload("READONLY_VIOLATION", "参数 keyword 不能为空。")
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    safe_limit = _parse_int(limit, 15, minimum=1, maximum=50)
    if _get_settings()["mock_mode"]:
        res = _mock_search_sp_catalog(kw, safe_limit)
    else:
        res = await _call_sp_manager(
            "GET",
            "/sp/search/",
            ctx=ctx,
            params={
                "keyword": kw,
                "database_name": database_name.strip() if database_name and database_name.strip() else None,
                "active_only": "true" if active_only else "false",
                "limit": safe_limit,
            },
            tool_name="search_sp_catalog",
            audit_hint=f"kw={kw[:32]}",
        )
    if res.get("ok") is False:
        return res
    table_checker = guard.make_table_checker(biz_uctx) if guard is not None else None
    res = _filter_golden_sql_items_by_datasource(res, policy)
    return apply_presentation_policy(
        annotate_restricted_tables(res, policy, table_checker=table_checker),
        policy,
    )


@mcp.tool()
async def trace_sp_lineage(
    target: str,
    direction: str = "both",
    depth: int = 2,
    active_only: bool = True,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    基于血缘图谱追踪指定物理表或存储过程的上下游依赖关系（1~3 跳）。

    适用场景：分析星环报表表的数据来源（上游）或影响范围（下游）。
    触发关键词：血缘、上下游依赖、来源表、影响分析、lineage。
    工具优先级：需要追踪星环表或存储过程血缘时**优先调用本工具**，不要手动 grep 本地 SQL 脚本。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    clean_target = (target or "").strip()
    if not clean_target:
        return _error_payload("READONLY_VIOLATION", "参数 target 不能为空。")
    clean_dir = (direction or "both").strip().lower()
    if clean_dir not in {"upstream", "downstream", "both"}:
        return _error_payload("READONLY_VIOLATION", "参数 direction 仅支持 upstream / downstream / both。")
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    safe_depth = _parse_int(depth, 2, minimum=1, maximum=3)
    if _get_settings()["mock_mode"]:
        res = _mock_trace_sp_lineage(clean_target, clean_dir, safe_depth)
    else:
        res = await _call_sp_manager(
            "GET",
            "/sp/lineage/",
            ctx=ctx,
            params={
                "target": clean_target,
                "direction": clean_dir,
                "depth": safe_depth,
                "active_only": "true" if active_only else "false",
            },
            tool_name="trace_sp_lineage",
            audit_hint=f"target={clean_target[:64]}",
        )
    if res.get("ok") is False:
        return res
    table_checker = guard.make_table_checker(biz_uctx) if guard is not None else None
    res = _filter_golden_sql_items_by_datasource(res, policy)
    return apply_presentation_policy(
        annotate_restricted_tables(res, policy, table_checker=table_checker),
        policy,
    )


@mcp.tool()
async def get_sp_detail(
    procedure_name: str,
    database_name: str | None = None,
    include_source: bool = True,
    max_source_chars: int = 12000,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    获取指定星环存储过程的元数据、AI 业务口径、审计摘要、读写表与源码。

    适用场景：深入查看特定星环存储过程的计算逻辑、输入输出表与完整 SQL 源码。
    触发关键词：存储过程详情、看源码、口径说明、读写表。
    工具优先级：查看星环存储过程细节时**优先调用本工具**。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    clean_proc = (procedure_name or "").strip()
    if not clean_proc:
        return _error_payload("READONLY_VIOLATION", "参数 procedure_name 不能为空。")
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    safe_chars = _parse_int(max_source_chars, 12000, minimum=500, maximum=30000)
    if _get_settings()["mock_mode"]:
        res = _mock_get_sp_detail(clean_proc, database_name, include_source)
    else:
        res = await _call_sp_manager(
            "GET",
            "/sp/detail/",
            ctx=ctx,
            params={
                "procedure_name": clean_proc,
                "database_name": database_name.strip() if database_name and database_name.strip() else None,
                "include_source": "true" if include_source else "false",
                "max_source_chars": safe_chars,
            },
            tool_name="get_sp_detail",
            audit_hint=f"proc={clean_proc[:64]}",
        )
    if res.get("ok") is False:
        return res
    table_checker = guard.make_table_checker(biz_uctx) if guard is not None else None
    res = _filter_golden_sql_items_by_datasource(res, policy)
    return apply_presentation_policy(
        annotate_restricted_tables(res, policy, table_checker=table_checker),
        policy,
    )


@mcp.tool()
async def diagnose_sp_changes(
    target: str | None = None,
    days: int = 15,
    depth: int = 2,
    limit: int = 20,
    max_diff_chars: int = 4000,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    排查指定表/存储过程及其上游血缘链路在近 N 天内的版本变更、Diff 与改动归因。

    适用场景：指标突然波动、数据口径异常时定位近期代码变更与责任归因。
    触发关键词：指标波动、口径变化、近期改动、版本变更、diff、排查原因。
    工具优先级：排查星环报表指标波动或变更原因时**优先调用本工具**。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    safe_days = _parse_int(days, 15, minimum=1, maximum=90)
    safe_depth = _parse_int(depth, 2, minimum=1, maximum=3)
    safe_limit = _parse_int(limit, 20, minimum=1, maximum=50)
    safe_diff_chars = _parse_int(max_diff_chars, 4000, minimum=500, maximum=20000)
    clean_target = target.strip() if target and target.strip() else None
    if _get_settings()["mock_mode"]:
        res = _mock_diagnose_sp_changes(clean_target, safe_days)
    else:
        res = await _call_sp_manager(
            "GET",
            "/sp/recent-changes/",
            ctx=ctx,
            params={
                "target": clean_target,
                "days": safe_days,
                "depth": safe_depth,
                "limit": safe_limit,
                "max_diff_chars": safe_diff_chars,
            },
            tool_name="diagnose_sp_changes",
            audit_hint=f"target={(clean_target or 'ALL')[:64]}",
        )
    if res.get("ok") is False:
        return res
    table_checker = guard.make_table_checker(biz_uctx) if guard is not None else None
    res = _filter_golden_sql_items_by_datasource(res, policy)
    return apply_presentation_policy(
        annotate_restricted_tables(res, policy, table_checker=table_checker),
        policy,
    )


@mcp.tool()
async def list_datasources(ctx: Context = None) -> dict[str, Any]:
    """
    列出当前已启用且允许查询的星环 DAAS 数据源别名与业务说明。

    适用场景：星环数仓查数前确认可用的 DAAS 数据源别名。
    触发关键词：星环数据源、DAAS 数据源、有哪些星环库。
    工具优先级：查询星环 DAAS 数据源时**优先调用本工具**（业务关系库请用 db-query）。
    """
    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err

    if _get_settings()["mock_mode"]:
        res = _mock_daas_datasources()
    else:
        res = await _call_sp_manager(
            "GET",
            "/daas/datasources/",
            ctx=ctx,
            tool_name="list_datasources",
        )
    if res.get("ok") is False:
        return res

    raw_ds = res.get("datasources")
    if isinstance(raw_ds, list):
        filtered_ds = [
            item
            for item in raw_ds
            if isinstance(item, dict)
            and is_datasource_allowed(str(item.get("datasource") or ""), policy)
            and (guard is None or guard.is_datasource_allowed(str(item.get("datasource") or ""), biz_uctx))
        ]
        res = dict(res)
        res["datasources"] = filtered_ds
        res["count"] = len(filtered_ds)
    return apply_presentation_policy(res, policy)


@mcp.tool()
async def list_tables(
    datasource: str,
    schema: str | None = None,
    keyword: str | None = None,
    limit: int = 200,
    ctx: Context = None,
) -> dict[str, Any]:
    """
    列出指定星环数据源中允许访问的表或视图（融合血缘产出表与 system.tables_v）。

    适用场景：浏览或按关键字检索星环 DAAS 数据源下可查询的表/视图。
    触发关键词：星环有哪些表、DAAS 找表、列出表。
    工具优先级：检索星环数仓物理表时**优先调用本工具**。
    """
    clean_ds = (datasource or "").strip()
    if not clean_ds:
        return _error_payload("READONLY_VIOLATION", "参数 datasource 不能为空。")

    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    ds_ok = (
        guard.is_datasource_allowed(clean_ds, biz_uctx)
        if guard is not None
        else is_datasource_allowed(clean_ds, policy)
    )
    if not ds_ok:
        return build_policy_refusal([], f"数据源 '{clean_ds}' 不在当前允许访问的数据源白名单中")

    safe_limit = _parse_int(limit, 200, minimum=1, maximum=200)
    if guard is not None:
        res = guard.list_authorized_tables(
            biz_uctx,
            datasource=clean_ds,
            schema=schema.strip() if schema and schema.strip() else None,
            keyword=keyword.strip() if keyword and keyword.strip() else None,
            limit=safe_limit,
        )
        return apply_presentation_policy(res, policy)

    if _get_settings()["mock_mode"]:
        res = _mock_daas_tables(clean_ds, keyword)
    else:
        res = await _call_sp_manager(
            "GET",
            "/daas/tables/",
            ctx=ctx,
            params={
                "datasource": clean_ds,
                "schema": schema.strip() if schema and schema.strip() else None,
                "keyword": keyword.strip() if keyword and keyword.strip() else None,
                "limit": safe_limit,
            },
            tool_name="list_tables",
            audit_hint=f"ds={clean_ds}",
        )
    if res.get("ok") is False:
        return res

    raw_tables = res.get("tables")
    if isinstance(raw_tables, list):
        filtered_tables = []
        for item in raw_tables:
            tname = item.get("table_name", "") if isinstance(item, dict) else str(item)
            if is_table_allowed(str(tname), policy):
                filtered_tables.append(item)
        res = dict(res)
        res["tables"] = filtered_tables
        res["count"] = len(filtered_tables)
    return apply_presentation_policy(res, policy)


@mcp.tool()
async def describe_table(
    datasource: str,
    table_name: str,
    sample_rows: int | None = None,
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查看星环指定表的字段定义、类型注释、脱敏列标记及脱敏样例数据。

    适用场景：编写星环只读 SQL 前确认字段名、类型与脱敏列限制。
    触发关键词：星环表结构、字段注释、脱敏列、看样例。
    工具优先级：查询星环表结构时**优先调用本工具**，不要盲猜字段名。
    """
    clean_ds = (datasource or "").strip()
    clean_tbl = (table_name or "").strip()
    if not clean_ds or not clean_tbl:
        return _error_payload("READONLY_VIOLATION", "参数 datasource 与 table_name 均不能为空。")

    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        return biz_err
    ds_ok = (
        guard.is_datasource_allowed(clean_ds, biz_uctx)
        if guard is not None
        else is_datasource_allowed(clean_ds, policy)
    )
    if not ds_ok:
        return build_policy_refusal([], f"数据源 '{clean_ds}' 不在当前允许访问的数据源白名单中")
    tbl_ok = (
        guard.is_table_allowed(clean_tbl, biz_uctx)
        if guard is not None
        else is_table_allowed(clean_tbl, policy)
    )
    if not tbl_ok:
        return build_policy_refusal([clean_tbl], f"表 '{clean_tbl}' 命中受控访问策略，禁止查看明细表结构")

    safe_sample = 0 if guard is not None else (
        _parse_int(sample_rows, 3, minimum=0, maximum=20) if sample_rows is not None else None
    )
    if _get_settings()["mock_mode"]:
        res = _mock_daas_describe(clean_ds, clean_tbl)
    else:
        res = await _call_sp_manager(
            "GET",
            "/daas/describe/",
            ctx=ctx,
            params={
                "datasource": clean_ds,
                "table_name": clean_tbl,
                "sample_rows": safe_sample,
            },
            tool_name="describe_table",
            audit_hint=f"ds={clean_ds},tbl={clean_tbl[:64]}",
        )
    if res.get("ok") is False:
        return res

    if guard is not None:
        res = dict(res)
        res.pop("sample_rows", None)
        res["_row_policy_hint"] = guard.build_describe_hint(clean_tbl, biz_uctx)
    else:
        raw_samples = res.get("sample_rows")
        if isinstance(raw_samples, list):
            masked_samples, masked_cols = desensitize_rows(raw_samples, policy)
            res = dict(res)
            res["sample_rows"] = masked_samples
            res["mask_applied"] = bool(masked_cols)
            res["masked_columns"] = masked_cols
    return apply_presentation_policy(res, policy)


@mcp.tool()
async def execute_readonly_query(
    datasource: str,
    sql: str,
    max_rows: int | None = None,
    columns_format: str | None = None,
    user_question: str | None = None,
    query_stage: str = "final",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    在指定星环数据源上执行单条只读 SQL，返回标准 columns 与 rows（可直接传给 echarts-viz 绘图）。
    提示：对于配置了脱敏列的数据源，请直接投影原始列名，不要对字段重命名或包裹表达式。

    参数说明：
    - user_question: 请原样填入用户本轮原始业务提问，禁止改写为子步骤描述（用于问数档案留痕与口径审计）。
    - query_stage: 查询阶段，仅支持 "explore"（探查口径/字段样例）或 "final"（正式取数结果），默认 "final"。

    适用场景：对星环数仓执行受控只读统计查询，并衔接 echarts-viz 生成图表。
    触发关键词：星环查数、DAAS 查询、执行星环 SQL、数仓统计。
    工具优先级：执行星环数仓只读查询时**优先调用本工具**，不要改用本地客户端或外部脚本。
    """
    start_ts = time.perf_counter()
    clean_ds = (datasource or "").strip()
    clean_sql = (sql or "").strip()
    if not clean_ds or not clean_sql:
        return _error_payload("READONLY_VIOLATION", "参数 datasource 与 sql 均不能为空。")

    clean_fmt: str | None = None
    if columns_format is not None and str(columns_format).strip():
        clean_fmt = str(columns_format).strip().lower()
        if clean_fmt not in {"lower", "upper", "raw"}:
            return _error_payload("READONLY_VIOLATION", "参数 columns_format 仅支持 lower / upper / raw。")

    clean_stage = (query_stage or "final").strip().lower()
    if clean_stage not in {"explore", "final"}:
        return _error_payload("READONLY_VIOLATION", "参数 query_stage 仅支持 explore / final。")

    clean_question = " ".join(str(user_question).split()) if user_question and str(user_question).strip() else ""

    policy = load_policy()
    guard, biz_uctx, biz_err = _require_business_context(ctx, policy)
    if biz_err is not None:
        duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
        uid_for_log = biz_uctx.user_id if biz_uctx and biz_uctx.user_id else _extract_user_id(ctx)
        org_for_log = biz_uctx.dept_code if biz_uctx else ""
        _emit_query_archive(
            user_id=uid_for_log,
            org_code=org_for_log,
            audience_mode=policy.audience_mode,
            datasource=clean_ds,
            user_question=clean_question,
            query_stage=clean_stage,
            is_explore_heuristic=is_explore_sql(clean_sql),
            tables_hit=[],
            sql_sha=hashlib.sha256(clean_sql.encode("utf-8")).hexdigest()[:12],
            row_count=0,
            duration_ms=duration_ms,
            status="identity_rejected",
            mask_applied=False,
            hit_scope="",
            raw_sql=clean_sql,
            rewritten_sql="",
            denial_reason=str(biz_err.get("message") or ""),
        )
        return biz_err

    if biz_uctx is not None:
        user_id = biz_uctx.user_id
        user_ctx = biz_uctx
    else:
        user_id = _extract_user_id(ctx)
        user_ctx = await resolve_user_context(user_id, transport=_get_custom_http_transport())
    sql_sha = hashlib.sha256(clean_sql.encode("utf-8")).hexdigest()[:12]
    tables_hit = extract_sql_tables(clean_sql)
    is_explore_heuristic = is_explore_sql(clean_sql)

    ds_ok = (
        guard.is_datasource_allowed(clean_ds, user_ctx)
        if guard is not None
        else is_datasource_allowed(clean_ds, policy)
    )
    if not ds_ok:
        duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
        msg = f"数据源 '{clean_ds}' 不在当前允许访问的数据源白名单中"
        _emit_query_archive(
            user_id=user_id,
            org_code=user_ctx.org_code,
            audience_mode=policy.audience_mode,
            datasource=clean_ds,
            user_question=clean_question,
            query_stage=clean_stage,
            is_explore_heuristic=is_explore_heuristic,
            tables_hit=tables_hit,
            sql_sha=sql_sha,
            row_count=0,
            duration_ms=duration_ms,
            status="policy_blocked",
            mask_applied=False,
            hit_scope=guard.resolve_user_scope(user_ctx) if guard is not None else None,
            raw_sql=clean_sql if guard is not None else None,
            rewritten_sql="" if guard is not None else None,
            denial_reason=msg if guard is not None else None,
        )
        return build_policy_refusal([], msg)

    exec_sql = clean_sql
    force_person_mask_cols: tuple[str, ...] = ()
    hit_scope: str | None = None
    rewritten_sql_for_log: str | None = None

    if guard is not None:
        async def _internal_sp_query(ds_name: str, q_sql: str, q_max_rows: int) -> dict[str, Any]:
            return await _call_sp_manager(
                "POST",
                "/daas/query/",
                ctx=ctx,
                json_body={"datasource": ds_name, "sql": q_sql, "max_rows": q_max_rows},
                extra_headers={"X-Daas-Query-Stage": "internal_org_tree"},
                tool_name="org_tree_sync",
                audit_hint=f"ds={ds_name}",
            )

        guard_res = await guard.validate_and_rewrite_sql(
            clean_sql,
            datasource=clean_ds,
            user_ctx=user_ctx,
            call_sp_manager=_internal_sp_query,
        )
        hit_scope = guard_res.hit_scope
        if guard_res.tables_hit:
            tables_hit = list(guard_res.tables_hit)
        if guard_res.refusal is not None:
            duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
            _emit_query_archive(
                user_id=user_id,
                org_code=user_ctx.org_code,
                audience_mode=policy.audience_mode,
                datasource=clean_ds,
                user_question=clean_question,
                query_stage=clean_stage,
                is_explore_heuristic=is_explore_heuristic,
                tables_hit=tables_hit,
                sql_sha=sql_sha,
                row_count=0,
                duration_ms=duration_ms,
                status="policy_blocked",
                mask_applied=False,
                hit_scope=hit_scope,
                raw_sql=clean_sql,
                rewritten_sql="",
                denial_reason=guard_res.denial_reason,
            )
            return guard_res.refusal
        exec_sql = guard_res.rewritten_sql
        rewritten_sql_for_log = exec_sql
        force_person_mask_cols = tuple(guard_res.force_person_mask_columns)
    else:
        blocked_tables = [tbl for tbl in tables_hit if not is_table_allowed(tbl, policy)]
        if blocked_tables:
            duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
            _emit_query_archive(
                user_id=user_id,
                org_code=user_ctx.org_code,
                audience_mode=policy.audience_mode,
                datasource=clean_ds,
                user_question=clean_question,
                query_stage=clean_stage,
                is_explore_heuristic=is_explore_heuristic,
                tables_hit=tables_hit,
                sql_sha=sql_sha,
                row_count=0,
                duration_ms=duration_ms,
                status="policy_blocked",
                mask_applied=False,
            )
            return build_policy_refusal(blocked_tables, "SQL 引用了受限明细表或敏感表")

    if max_rows is None:
        effective_max_rows = policy.max_rows_cap
    else:
        requested_rows = _parse_int(max_rows, policy.max_rows_cap, minimum=1, maximum=500)
        effective_max_rows = min(requested_rows, policy.max_rows_cap)

    if _get_settings()["mock_mode"]:
        res = _mock_daas_query(clean_ds, effective_max_rows)
    else:
        body: dict[str, Any] = {
            "datasource": clean_ds,
            "sql": exec_sql,
            "max_rows": effective_max_rows,
        }
        if clean_fmt is not None:
            body["columns_format"] = clean_fmt

        extra_headers: dict[str, str] = {"X-Daas-Query-Stage": clean_stage}
        if clean_question:
            extra_headers["X-Daas-User-Question"] = quote(clean_question, safe="")

        res = await _call_sp_manager(
            "POST",
            "/daas/query/",
            ctx=ctx,
            json_body=body,
            extra_headers=extra_headers,
            tool_name="execute_readonly_query",
            audit_hint=f"ds={clean_ds},sql_sha={sql_sha},stage={clean_stage}",
        )

    duration_ms = round((time.perf_counter() - start_ts) * 1000, 2)
    if res.get("ok") is False:
        _emit_query_archive(
            user_id=user_id,
            org_code=user_ctx.org_code,
            audience_mode=policy.audience_mode,
            datasource=clean_ds,
            user_question=clean_question,
            query_stage=clean_stage,
            is_explore_heuristic=is_explore_heuristic,
            tables_hit=tables_hit,
            sql_sha=sql_sha,
            row_count=0,
            duration_ms=duration_ms,
            status=str(res.get("error_code") or "error"),
            mask_applied=False,
            hit_scope=hit_scope,
            raw_sql=clean_sql if guard is not None else None,
            rewritten_sql=rewritten_sql_for_log,
            denial_reason=str(res.get("message") or "") if guard is not None else None,
        )
        return res

    raw_rows = res.get("rows") if isinstance(res.get("rows"), list) else []
    if guard is not None:
        masked_rows, masked_columns = desensitize_rows(
            raw_rows,
            policy,
            force_person_mask_columns=force_person_mask_cols,
            allow_long_unmatched=False,
        )
    else:
        masked_rows, masked_columns = desensitize_rows(raw_rows, policy)
    mask_applied = bool(masked_columns)
    row_count = res.get("row_count") if res.get("row_count") is not None else len(masked_rows)
    truncated = bool(res.get("truncated", False))
    columns = (
        res.get("columns")
        if isinstance(res.get("columns"), list)
        else (list(masked_rows[0].keys()) if masked_rows and isinstance(masked_rows[0], dict) else [])
    )

    # 重组返回 JSON 顶层键顺序：确保核心概要字段排在 rows 之前，防止 ACH 2000 字符截断丢失概要信息
    ordered: dict[str, Any] = {
        "ok": True,
        "row_count": row_count,
        "truncated": truncated,
        "columns": columns,
        "mask_applied": mask_applied,
        "masked_columns": masked_columns,
        "tables_hit": tables_hit,
        "query_stage": clean_stage,
    }
    for meta_key in ("datasource", "max_rows_applied", "execution_ms"):
        if meta_key in res and meta_key not in ordered:
            ordered[meta_key] = res[meta_key]
    if policy.audience_mode != "tech" and policy.presentation_rule:
        ordered["_presentation_rule"] = policy.presentation_rule
    ordered["rows"] = masked_rows
    for extra_key, extra_val in res.items():
        if extra_key not in ordered:
            ordered[extra_key] = extra_val

    _emit_query_archive(
        user_id=user_id,
        org_code=user_ctx.org_code,
        audience_mode=policy.audience_mode,
        datasource=clean_ds,
        user_question=clean_question,
        query_stage=clean_stage,
        is_explore_heuristic=is_explore_heuristic,
        tables_hit=tables_hit,
        sql_sha=sql_sha,
        row_count=int(row_count) if isinstance(row_count, int) else len(masked_rows),
        duration_ms=duration_ms,
        status="ok",
        mask_applied=mask_applied,
        hit_scope=hit_scope,
        raw_sql=clean_sql if guard is not None else None,
        rewritten_sql=rewritten_sql_for_log,
        denial_reason="" if guard is not None else None,
    )
    return ordered


def run_server() -> None:
    """启动 MCP streamable-http 服务入口（供 server.py 及衍生业务版复用）。"""
    mcp.run(transport="streamable-http", host=MCP_HOST, port=MCP_PORT)
