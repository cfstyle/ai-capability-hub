# -*- coding: utf-8 -*-
"""
全行制度与职责查询 MCP 服务 (policy-query v2.0.3)
极薄 HTTP 代理架构：通过 httpx.AsyncClient(trust_env=False) 转发至 smart-extraction
的 /api/mcp/policy/* 内部只读桥接接口。
协议: FastMCP + streamable-http, GET /healthz
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

try:
    from fastmcp import Context, FastMCP
    MCPServer = None
except ModuleNotFoundError:
    try:
        from mcp.server.mcpserver import Context, MCPServer
        FastMCP = None
    except ModuleNotFoundError:
        MCPServer = None
        from mcp.server.fastmcp import Context, FastMCP

SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "policy-query")
SERVICE_VERSION = "2.0.3"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
LOG = logging.getLogger("policy_query.server")

STANDARD_ERROR_CODES = frozenset({
    "INVALID_CREDENTIALS",
    "NOT_FOUND",
    "AMBIGUOUS_POLICY",
    "INVALID_ARGUMENT",
    "DOWNSTREAM_UNAVAILABLE",
})

# 允许单元测试注入自定义 httpx.AsyncBaseTransport（生产默认 None）
_CUSTOM_HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _parse_int(value: Any, default: int, minimum: int = 1, maximum: int = 300) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _get_settings() -> dict[str, Any]:
    """按需动态读取运行期配置，严禁模块导入时冻结环境变量。"""
    base_url = os.getenv("SMART_EXTRACTION_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    prefix = os.getenv("SMART_EXTRACTION_API_PREFIX", "/api/mcp/policy").strip()
    if not prefix:
        prefix = "/api/mcp/policy"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/")
    return {
        "base_url": base_url,
        "api_prefix": prefix,
        "api_key": os.getenv("SMART_EXTRACTION_API_KEY", "").strip(),
        "timeout_seconds": _parse_int(os.getenv("SMART_EXTRACTION_TIMEOUT_SECONDS"), 25, minimum=3, maximum=300),
        "mock_mode": _parse_bool(os.getenv("MOCK_MODE"), False),
    }


def _get_hub_user_id(ctx: Context | None = None) -> str:
    """提取 X-Hub-User-Id 请求头，未传或非 HTTP 上下文时安全降级。"""
    if ctx is not None:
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
    try:
        from fastmcp.server.dependencies import get_http_request

        req = get_http_request()
        headers = getattr(req, "headers", None) if req is not None else None
        if headers:
            uid = headers.get("x-hub-user-id") or headers.get("X-Hub-User-Id")
            if uid and str(uid).strip():
                return str(uid).strip()
    except Exception:
        pass
    try:
        from fastmcp.server.dependencies import get_http_headers

        try:
            headers = get_http_headers(include_all=True) or {}
        except TypeError:
            headers = get_http_headers() or {}
        uid = headers.get("x-hub-user-id") or headers.get("X-Hub-User-Id")
        if uid and str(uid).strip():
            return str(uid).strip()
    except Exception:
        pass
    return "anonymous"


def _error_payload(error_code: str, message: str) -> dict[str, Any]:
    code = error_code if error_code in STANDARD_ERROR_CODES else "DOWNSTREAM_UNAVAILABLE"
    return {
        "ok": False,
        "success": False,
        "error_code": code,
        "error": message,
        "message": message,
    }


def _ensure_envelope(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return _error_payload("DOWNSTREAM_UNAVAILABLE", "smart-extraction 返回了非 JSON 对象响应。")
    out = dict(payload)
    if "ok" in out and "success" not in out:
        out["success"] = bool(out["ok"])
    elif "success" in out and "ok" not in out:
        out["ok"] = bool(out["success"])
    elif "ok" not in out and "success" not in out:
        is_err = bool(out.get("error_code"))
        out["ok"] = not is_err
        out["success"] = not is_err
    return out


def _normalize_http_error(status_code: int, body: Any) -> dict[str, Any]:
    if isinstance(body, dict):
        raw_code = str(body.get("error_code", "")).strip()
        raw_msg = str(body.get("message") or body.get("error") or body.get("detail") or "").strip()
        if raw_code in STANDARD_ERROR_CODES and raw_msg:
            return _error_payload(raw_code, raw_msg)
        if status_code in (401, 403):
            return _error_payload(
                "INVALID_CREDENTIALS",
                raw_msg or "smart-extraction 内部鉴权失败，请检查 SMART_EXTRACTION_API_KEY。",
            )
        if status_code == 404:
            return _error_payload("NOT_FOUND", raw_msg or "未找到目标制度或桥接接口。")
        if status_code == 409:
            return _error_payload("AMBIGUOUS_POLICY", raw_msg or "匹配到多份制度，请进一步指定文号或精确制度名称。")
        if status_code in (400, 422):
            return _error_payload("INVALID_ARGUMENT", raw_msg or "请求参数未通过 smart-extraction 校验。")
        return _error_payload("DOWNSTREAM_UNAVAILABLE", raw_msg or f"smart-extraction 返回异常状态码 {status_code}。")
    if status_code in (401, 403):
        return _error_payload("INVALID_CREDENTIALS", "smart-extraction 内部鉴权失败，请检查 SMART_EXTRACTION_API_KEY。")
    if status_code == 404:
        return _error_payload("NOT_FOUND", "未找到目标制度或桥接接口。")
    if status_code == 409:
        return _error_payload("AMBIGUOUS_POLICY", "匹配到多份制度，请进一步指定文号或精确制度名称。")
    if status_code in (400, 422):
        return _error_payload("INVALID_ARGUMENT", "请求参数校验失败。")
    return _error_payload("DOWNSTREAM_UNAVAILABLE", f"smart-extraction 返回异常 HTTP {status_code}。")


async def _call_bridge(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    ctx: Context | None = None,
    timeout_override: int | None = None,
) -> dict[str, Any]:
    cfg = _get_settings()
    if not cfg["api_key"]:
        return _error_payload(
            "INVALID_CREDENTIALS",
            "未配置 SMART_EXTRACTION_API_KEY（请在管理后台配置或开启 MOCK_MODE=true 联调）。",
        )
    if not cfg["base_url"]:
        return _error_payload("DOWNSTREAM_UNAVAILABLE", "未配置 SMART_EXTRACTION_BASE_URL。")

    clean_path = path if path.startswith("/") else "/" + path
    url = f"{cfg['base_url']}{cfg['api_prefix']}{clean_path}"
    req_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    headers = {
        "Accept": "application/json",
        "X-Internal-Api-Key": cfg["api_key"],
        "X-Hub-User-Id": _get_hub_user_id(ctx),
    }
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout_override or cfg["timeout_seconds"]),
        "trust_env": False,
    }
    if _CUSTOM_HTTP_TRANSPORT is not None:
        client_kwargs["transport"] = _CUSTOM_HTTP_TRANSPORT

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(url, params=req_params, headers=headers)
    except httpx.TimeoutException:
        return _error_payload("DOWNSTREAM_UNAVAILABLE", f"smart-extraction 请求超时（>{timeout_override or cfg['timeout_seconds']}s）。")
    except httpx.HTTPError as exc:
        return _error_payload("DOWNSTREAM_UNAVAILABLE", f"无法连接 smart-extraction 桥接服务（{exc.__class__.__name__}）。")

    try:
        body = resp.json()
    except ValueError:
        body = None

    if resp.status_code >= 400:
        return _normalize_http_error(resp.status_code, body)
    return _ensure_envelope(body)


def _mock_overview() -> dict[str, Any]:
    return {
        "ok": True,
        "success": True,
        "source": "mock_smart_extraction",
        "policy_count": 307,
        "duty_count": 4820,
        "prohibition_count": 1360,
        "regulation_count": 945,
        "top_departments": ["信息科技部", "法律合规部", "风险管理部", "零售金融部", "运营管理部"],
    }


def _mock_response(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    if endpoint == "overview":
        return _mock_overview()
    if endpoint == "search":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "total": 1,
            "items": [
                {
                    "policy_id": "MOCK-POL-001",
                    "policy_name": "信息科技风险管理办法",
                    "doc_no": "皋农商银〔2025〕102号",
                    "publish_date": "2025-06-15",
                    "department": params.get("department") or "信息科技部",
                    "duty_count": 18,
                    "prohibition_count": 6,
                }
            ],
        }
    if endpoint == "detail":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "policy_id": params.get("policy_key") or "MOCK-POL-001",
            "policy_name": "信息科技风险管理办法",
            "doc_no": "皋农商银〔2025〕102号",
            "items": [
                {
                    "record_type": params.get("record_type") or "职责",
                    "department": params.get("department") or "信息科技部",
                    "risk_level": params.get("risk_level") or "高",
                    "location": "第三章 第十二条",
                    "content": "信息科技部牵头开展年度信息科技风险评估与应急演练。",
                }
            ],
        }
    if endpoint == "duties":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "department": params.get("department") or "信息科技部",
            "total": 1,
            "items": [
                {
                    "policy_name": "信息科技风险管理办法",
                    "doc_no": "皋农商银〔2025〕102号",
                    "record_type": params.get("record_type") or "职责",
                    "responsibility_type": params.get("responsibility_type") or "牵头",
                    "risk_level": params.get("risk_level") or "高",
                    "location": "第三章 第十二条",
                    "content": "牵头组织信息科技外包风险评估与年度应急演练。",
                }
            ],
        }
    if endpoint == "deliverables":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "period": params.get("period") or "all",
            "total": 1,
            "items": [
                {
                    "policy_name": "信息科技外包管理办法",
                    "department": params.get("department") or "信息科技部",
                    "period": "年度",
                    "deadline_hint": "每年12月31日前",
                    "content": "每年开展一次信息科技重要外包机构风险评估并报备。",
                }
            ],
        }
    if endpoint == "owner":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "topic": params.get("topic") or "",
            "use_semantic": bool(params.get("use_semantic", True)),
            "lead_departments": ["信息科技部"],
            "co_departments": ["法律合规部", "风险管理部"],
            "items": [
                {
                    "policy_name": "信息科技风险管理办法",
                    "doc_no": "皋农商银〔2025〕102号",
                    "department": "信息科技部",
                    "responsibility_type": "牵头",
                    "location": "第三章 第十二条",
                    "content": "信息科技部牵头全行信息科技风险评估工作。",
                }
            ],
        }
    if endpoint == "regulations":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "total": 1,
            "items": [
                {
                    "regulation_name": params.get("regulation_keyword") or "商业银行信息科技风险管理指引",
                    "regulation_scope": params.get("regulation_scope") or "外部监管规则",
                    "policy_name": "信息科技风险管理办法",
                    "doc_no": "皋农商银〔2025〕102号",
                    "location": "第一章 第一条",
                }
            ],
        }
    if endpoint == "fulltext":
        return {
            "ok": True,
            "success": True,
            "source": "mock_smart_extraction",
            "policy_key": params.get("policy_key") or "MOCK-POL-001",
            "policy_name": "信息科技风险管理办法",
            "doc_no": "皋农商银〔2025〕102号",
            "location": params.get("location") or "全文",
            "content": "第一条 为加强本行信息科技风险管理，依据《商业银行信息科技风险管理指引》制定本办法。",
            "truncated": False,
        }
    return _error_payload("NOT_FOUND", f"未知 mock 端点: {endpoint}")


if MCPServer is not None:
    mcp = MCPServer(SERVICE_NAME)
else:
    mcp = FastMCP(
        name=SERVICE_NAME,
        instructions=(
            "全行内部制度、部门职责、红线禁止事项、外规引用及制度原文条款只读查询服务（极薄代理对接 smart-extraction）。"
            "回答时务必附带依据制度名称、文号与具体条款位置。"
        ),
    )


@mcp.resource("policy://catalog/overview")
async def resource_catalog_overview() -> str:
    """当前全行制度库的数据源、制度总数、职责/禁止/外规条数与高频部门概览。"""
    if _get_settings()["mock_mode"]:
        return json.dumps(_mock_overview(), ensure_ascii=False, indent=2)
    res = await _call_bridge("/overview")
    return json.dumps(res, ensure_ascii=False, indent=2)


@mcp.tool()
async def search_policies(
    keyword: str = "",
    doc_no: str = "",
    department: str = "",
    limit: int = 20,
    offset: int = 0,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """按关键词、发文文号或归属/涉及部门检索全行制度清单，返回制度名称、文号、发布日期与条款条数统计。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    params = {
        "keyword": keyword,
        "doc_no": doc_no,
        "department": department,
        "limit": _parse_int(limit, 20, 1, 100),
        "offset": max(0, int(offset)),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("search", params)
    return await _call_bridge("/search", params=params, ctx=ctx)


@mcp.tool()
async def get_policy_detail(
    policy_key: str,
    record_type: str = "",
    risk_level: str = "",
    department: str = "",
    limit: int = 40,
    offset: int = 0,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """查看单份制度的元数据、涉及部门分布及明细条款（含条款位置与原文核心证据）。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    if not (policy_key or "").strip():
        return _error_payload("INVALID_ARGUMENT", "policy_key 不能为空。")
    params = {
        "policy_key": policy_key.strip(),
        "record_type": record_type,
        "risk_level": risk_level,
        "department": department,
        "limit": _parse_int(limit, 40, 1, 100),
        "offset": max(0, int(offset)),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("detail", params)
    return await _call_bridge("/detail", params=params, ctx=ctx)


@mcp.tool()
async def query_department_duties(
    department: str,
    record_type: str = "",
    responsibility_type: str = "",
    risk_level: str = "",
    keyword: str = "",
    include_generic_subjects: bool = False,
    limit: int = 40,
    offset: int = 0,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """按部门名称（自动走全行标准部门别名归一化）查询合规职责与红线禁止清单。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    if not (department or "").strip():
        return _error_payload("INVALID_ARGUMENT", "department 不能为空。")
    params = {
        "department": department.strip(),
        "record_type": record_type,
        "responsibility_type": responsibility_type,
        "risk_level": risk_level,
        "keyword": keyword,
        "include_generic_subjects": str(bool(include_generic_subjects)).lower(),
        "limit": _parse_int(limit, 40, 1, 100),
        "offset": max(0, int(offset)),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("duties", params)
    return await _call_bridge("/duties", params=params, ctx=ctx)


@mcp.tool()
async def query_periodic_deliverables(
    period: str = "all",
    department: str = "",
    keyword: str = "",
    include_generic_subjects: bool = True,
    limit: int = 40,
    offset: int = 0,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """按周期（月度/季度/半年度/年度/定期）与部门检索制度中规定的定期动作与交付物督办清单。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    params = {
        "period": period,
        "department": department,
        "keyword": keyword,
        "include_generic_subjects": str(bool(include_generic_subjects)).lower(),
        "limit": _parse_int(limit, 40, 1, 100),
        "offset": max(0, int(offset)),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("deliverables", params)
    return await _call_bridge("/deliverables", params=params, ctx=ctx)


@mcp.tool()
async def find_duty_owner(
    topic: str,
    limit: int = 30,
    use_semantic: bool = True,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """输入具体业务或合规工作事项关键词，跨全行制度语义反查牵头部门、配合部门、独立履职主体、禁止红线及依据条款原文。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    if not (topic or "").strip():
        return _error_payload("INVALID_ARGUMENT", "topic 不能为空。")
    params = {
        "topic": topic.strip(),
        "limit": _parse_int(limit, 30, 1, 100),
        "use_semantic": str(bool(use_semantic)).lower(),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("owner", params)
    return await _call_bridge("/owner", params=params, ctx=ctx)


@mcp.tool()
async def query_external_regulations(
    regulation_keyword: str = "",
    regulation_scope: str = "",
    limit: int = 40,
    offset: int = 0,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """输入外部监管规则、上级制度或本行内规名称关键词，反查本行受影响的内部制度清单与具体引用条款。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    params = {
        "regulation_keyword": regulation_keyword,
        "regulation_scope": regulation_scope,
        "limit": _parse_int(limit, 40, 1, 100),
        "offset": max(0, int(offset)),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("regulations", params)
    return await _call_bridge("/regulations", params=params, ctx=ctx)


@mcp.tool()
async def read_policy_fulltext(
    policy_key: str,
    keyword: str = "",
    location: str = "",
    max_chars: int = 6000,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """查阅制度 Word 完整章节原文、审批额度表与实施细则，支持按关键词或条款位置定位裁剪返回。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。"""
    if not (policy_key or "").strip():
        return _error_payload("INVALID_ARGUMENT", "policy_key 不能为空。")
    params = {
        "policy_key": policy_key.strip(),
        "keyword": keyword,
        "location": location,
        "max_chars": _parse_int(max_chars, 6000, 100, 8000),
    }
    if _get_settings()["mock_mode"]:
        return _mock_response("fulltext", params)
    return await _call_bridge("/fulltext", params=params, ctx=ctx)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    cfg = _get_settings()
    bridge_configured = bool(cfg["base_url"] and cfg["api_key"])
    payload: dict[str, Any] = {
        "status": "ok",
        "service_id": "policy-query",
        "version": SERVICE_VERSION,
        "mode": "mock" if cfg["mock_mode"] else "proxy",
        "bridge_configured": bridge_configured,
    }
    if cfg["mock_mode"]:
        payload["overview"] = _mock_overview()
    elif bridge_configured:
        ov = await _call_bridge("/overview", timeout_override=3)
        payload["overview"] = ov
    return JSONResponse(payload)


def main() -> None:
    host = os.getenv("MCP_HOST", "0.0.0.0")
    port = int(os.getenv("MCP_PORT", os.getenv("PORT", "8000")))
    mcp.run(transport="streamable-http", host=host, port=port)


if __name__ == "__main__":
    main()
