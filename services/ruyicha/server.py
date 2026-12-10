# -*- coding: utf-8 -*-
"""
如E查企业全景查询 MCP 服务 (ruyicha v1.0.0)
严格遵循 ACH 内置插件规范：FastMCP + streamable-http + GET /healthz + X-Hub-User-Id。
覆盖 7 个实测验证可用的企业只读尽调工具，零新增外部依赖。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

try:
    from mcp.server.mcpserver import Context, MCPServer
except ModuleNotFoundError as exc:
    if exc.name != "mcp.server.mcpserver":
        raise
    from mcp.server.fastmcp import Context, FastMCP

    MCPServer = None

from client import RateLimitExceeded, RuyichaClient, get_runtime_settings  # noqa: E402
from dlp import sanitize_output  # noqa: E402
from envelope import (  # noqa: E402
    extract_e3_judicial_cases,
    extract_e3_list,
    extract_e3_tdata,
    unwrap_e2_list,
    unwrap_e2_tdata,
    unwrap_e3_response,
    unwrap_e4_nsec,
)
from graph import build_echarts_graph_option, build_genealogy_summary, extract_beneficial_owners  # noqa: E402
from normalizer import (  # noqa: E402
    clean_empty,
    infer_key_type,
    is_revoked_status,
    parse_amount_wan,
    to_fullwidth_parens,
    truncate_text,
    validate_and_clean_keyword,
)

SERVICE_VERSION = "1.1.3"
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_PORT", "8000"))
MCP_SERVICE_NAME = os.getenv("MCP_SERVICE_NAME", "ruyicha")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(MCP_SERVICE_NAME)

if MCPServer is not None:
    mcp = MCPServer(MCP_SERVICE_NAME)
else:
    mcp = FastMCP(MCP_SERVICE_NAME)

_CLIENT = RuyichaClient()
_CUSTOM_HTTP_TRANSPORT = None


def _sync_transport() -> None:
    _CLIENT.custom_transport = _CUSTOM_HTTP_TRANSPORT


def _extract_user_id(ctx: Context | None) -> str:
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


def _clamp_int(val: Any, default: int, minimum: int = 1, maximum: int = 50) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _err(error_code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error_code": error_code, "message": message}


def _finalize(payload: dict[str, Any]) -> dict[str, Any]:
    mask_name = get_runtime_settings()["mask_person_name"]
    return sanitize_output(payload, mask_person_name=mask_name)


def _check_user_quota(ctx: Context | None) -> tuple[str, dict[str, Any] | None]:
    uid = _extract_user_id(ctx)
    try:
        _CLIENT.check_rate_limit(uid)
    except RateLimitExceeded as exc:
        return uid, _err("RATE_LIMITED", str(exc))
    return uid, None


async def _resolve_entity_identifiers(enterprise_key: str) -> tuple[str, str, str]:
    """确保拿齐 (ent_name, credit_code, key_type)；若仅有企业名且需 credit_code，自动查 002001 补全。"""
    key_type, _kw_type, sem_type = infer_key_type(enterprise_key)
    if sem_type == "credit_code":
        ok, resp, _hit, _err_msg = await _CLIENT.call_rgapi(
            "002001", {"key": enterprise_key, "keyType": "33"}, cache_tier="profile"
        )
        if ok:
            uok, items, _tot, _note = unwrap_e2_list(resp, "model_1")
            if uok and items:
                ent_name = str(clean_empty(items[0].get("ENTNAME")) or enterprise_key)
                return ent_name, enterprise_key, "33"
        return enterprise_key, enterprise_key, "33"

    ok, resp, _hit, _err_msg = await _CLIENT.call_rgapi(
        "002001", {"key": enterprise_key, "keyType": key_type}, cache_tier="profile"
    )
    if ok:
        uok, items, _tot, _note = unwrap_e2_list(resp, "model_1")
        if uok and items:
            row = items[0]
            ent_name = str(clean_empty(row.get("ENTNAME")) or enterprise_key)
            cc = str(clean_empty(row.get("CREDITCODE")) or clean_empty(row.get("ORGCODES")) or "")
            return ent_name, cc, "33" if cc else key_type
    return enterprise_key, "", key_type


# ---------------------------------------------------------------------------
# MOCK_MODE 内置演示数据（便于外网联调）
# ---------------------------------------------------------------------------
def _mock_profile(key: str) -> dict[str, Any]:
    return {
        "ok": True,
        "entity": {"ent_name": "示例科技有限公司", "credit_code": "91320682MA1XXXXXXX", "key_type": "credit_code"},
        "data": {
            "ent_name": "示例科技有限公司",
            "credit_code": "91320682MA1XXXXXXX",
            "reg_no": "320682000123456",
            "fr_name": "张伟",
            "ent_status": "在营（开业）",
            "is_revoked": False,
            "ent_type": "有限责任公司",
            "es_date": "2018-05-12",
            "reg_cap": {"amount": 5000.0, "unit": "万元", "currency": "人民币元"},
            "industry": "软件和信息技术服务业",
            "address": "如皋市如城街道示例路88号",
            "scope": "软件开发；信息技术咨询服务；数据加工处理服务。",
        },
        "meta": {"source": "mock", "cache_hit": False, "input_key": key},
    }


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    settings = get_runtime_settings()
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "service": MCP_SERVICE_NAME,
            "version": SERVICE_VERSION,
            "mode": "mock" if settings["mock_mode"] else "proxy",
            "rgapi_configured": bool(settings["rgapi_base_url"] and settings["rgapi_app_id"]),
            "max_concurrency": settings["max_concurrency"],
            "mask_person_name": settings["mask_person_name"],
        },
    )


@mcp.tool()
async def search_enterprise(
    keyword: str,
    limit: int = 10,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    按企业简称、全称或统一社会信用代码模糊检索企业候选清单，用于查询前确认唯一主体。

    适用场景：用户只提供了企业简称或不确定全称时，先消歧再调用画像/股东/风险/族谱工具。
    触发关键词：如E查、查企业、企业搜索、工商查询、对公尽调。
    工具优先级：查询行内企业工商或关联信息前，若未拿到精确全称或信用代码，**优先调用本工具**。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        kw = validate_and_clean_keyword(keyword, field_name="keyword")
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_limit = _clamp_int(limit, 10, 1, 20)
    if get_runtime_settings()["mock_mode"]:
        return _finalize(
            {
                "ok": True,
                "count": 1,
                "candidates": [
                    {
                        "ent_name": f"{kw}（示例匹配企业）",
                        "credit_code": "91320682MA1XXXXXXX",
                        "reg_no": "320682000123456",
                        "ent_status": "在营（开业）",
                        "fr_name": "张伟",
                        "reg_cap": {"amount": 5000.0, "unit": "万元", "currency": "人民币元"},
                        "es_date": "2018-05-12",
                    }
                ],
                "meta": {"source": "mock", "note": "请确认唯一目标企业后再查询详情"},
            }
        )

    ok, resp, cache_hit, err_msg = await _CLIENT.call_nsec(
        "/nsec/jobs/baseinfo_single/", {"keyword": kw}, cache_tier="profile"
    )
    candidates: list[dict[str, Any]] = []
    source = "nsec:baseinfo_single"
    if ok:
        uok, rows, _note = unwrap_e4_nsec(resp)
        if uok:
            for row in rows[:safe_limit]:
                candidates.append(
                    {
                        "ent_name": clean_empty(row.get("ENTNAME")),
                        "credit_code": clean_empty(row.get("CREDITCODE")),
                        "reg_no": clean_empty(row.get("REGNO")),
                        "ent_status": clean_empty(row.get("ENTSTATUS")),
                        "is_revoked": is_revoked_status(row.get("ENTSTATUS")),
                        "fr_name": clean_empty(row.get("FRNAME")),
                        "reg_cap": parse_amount_wan(row.get("REGCAP"), currency=row.get("REGCAPCUR")),
                        "es_date": clean_empty(row.get("ESDATE")),
                        "address": clean_empty(row.get("DOM")),
                    }
                )

    if not candidates:
        key_type, _, _ = infer_key_type(kw)
        ok2, resp2, hit2, err2 = await _CLIENT.call_rgapi(
            "002001", {"key": kw, "keyType": key_type}, cache_tier="profile"
        )
        if not ok2 and not ok:
            return _err("DOWNSTREAM_UNAVAILABLE", err2 or err_msg or "企业检索服务不可用")
        if ok2:
            source = "rgapi:002001"
            cache_hit = hit2
            uok2, rows2, _tot, _note2 = unwrap_e2_list(resp2, "model_1")
            if uok2:
                for row in rows2[:safe_limit]:
                    candidates.append(
                        {
                            "ent_name": clean_empty(row.get("ENTNAME")),
                            "credit_code": clean_empty(row.get("CREDITCODE")),
                            "reg_no": clean_empty(row.get("REGNO")),
                            "ent_status": clean_empty(row.get("ENTSTATUS")),
                            "is_revoked": is_revoked_status(row.get("ENTSTATUS")),
                            "fr_name": clean_empty(row.get("FRNAME")),
                            "reg_cap": parse_amount_wan(row.get("REGCAP"), currency=row.get("REGCAPCUR")),
                            "es_date": clean_empty(row.get("ESDATE")),
                            "address": clean_empty(row.get("DOM")),
                        }
                    )

    logger.info("audit tool=search_enterprise user_id=%s kw=%s count=%s", uid, kw[:24], len(candidates))
    return _finalize(
        {
            "ok": True,
            "count": len(candidates),
            "candidates": candidates,
            "meta": {
                "source": source,
                "cache_hit": cache_hit,
                "note": "如命中多家候选企业，请先向用户确认目标企业全称或统一社会信用代码。" if len(candidates) > 1 else None,
            },
        }
    )


@mcp.tool()
async def get_enterprise_profile(
    enterprise_key: str,
    include_united_credit: bool = False,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查询企业工商基础画像（法人、注册/实缴资本、成立日期、经营状态、行业、地址、经营范围等）。
    可选开启 include_united_credit=True 补充联合征信基础信息、企业规模标签与脱敏联系方式。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    if get_runtime_settings()["mock_mode"]:
        return _finalize(_mock_profile(clean_key))

    key_type, kw_type, sem_type = infer_key_type(clean_key)
    ok, resp, cache_hit, err_msg = await _CLIENT.call_rgapi(
        "002001", {"key": clean_key, "keyType": key_type}, cache_tier="profile"
    )
    if not ok:
        return _err("DOWNSTREAM_UNAVAILABLE", err_msg or "002001 查询失败")

    uok, items, _tot, note = unwrap_e2_list(resp, "model_1")
    if not uok:
        return _err("DOWNSTREAM_UNAVAILABLE", note or "002001 解析失败")
    if not items:
        return _finalize({"ok": True, "found": False, "data": None, "meta": {"source": "rgapi:002001", "note": note}})

    row = items[0]
    ent_name = str(clean_empty(row.get("ENTNAME")) or clean_key)
    credit_code = str(clean_empty(row.get("CREDITCODE")) or "")
    profile: dict[str, Any] = {
        "ent_name": ent_name,
        "ent_name_old": clean_empty(row.get("ENTNAME_OLD")),
        "credit_code": credit_code or None,
        "reg_no": clean_empty(row.get("REGNO")),
        "org_codes": clean_empty(row.get("ORGCODES")),
        "fr_name": clean_empty(row.get("FRNAME")),
        "ent_status": clean_empty(row.get("ENTSTATUS")),
        "is_revoked": is_revoked_status(row.get("ENTSTATUS")),
        "ent_type": clean_empty(row.get("ENTTYPE")),
        "es_date": clean_empty(row.get("ESDATE")),
        "appr_date": clean_empty(row.get("APPRDATE")),
        "op_from": clean_empty(row.get("OPFROM")),
        "op_to": clean_empty(row.get("OPTO")),
        "reg_cap": parse_amount_wan(row.get("REGCAP"), source_unit="wan", currency=row.get("REGCAPCUR")),
        "paid_in_cap": parse_amount_wan(
            row.get("PAIDINCAP") or row.get("RECCAP"), source_unit="wan", currency=row.get("REGCAPCUR")
        ),
        "emp_num": clean_empty(row.get("EMPNUM")),
        "industry": clean_empty(row.get("INDUSTRYCONAME")),
        "reg_org": clean_empty(row.get("REGORG")),
        "region": clean_empty(row.get("REGORGDISTRICT")) or clean_empty(row.get("REGORGCITY")),
        "address": clean_empty(row.get("DOM")),
        "tel": clean_empty(row.get("TEL")),
        "scope": truncate_text(row.get("ZSOPSCOPE") or row.get("ABUITEM"), 300),
    }

    sources = ["rgapi:002001"]
    warnings: list[str] = []
    if include_united_credit:
        uc_key = credit_code or ent_name
        _, uc_kw_type, _ = infer_key_type(uc_key)
        uc_task = _CLIENT.call_rgapi(
            "002032",
            {"keyword": to_fullwidth_parens(uc_key), "keywordType": uc_kw_type},
            cache_tier="profile",
        )
        size_task = _CLIENT.call_nsec("/nsec/ent_size/", {"keyword": credit_code or ent_name}, cache_tier="profile")
        contact_task = _CLIENT.call_nsec("/nsec/contract_info/", {"name": ent_name}, cache_tier="profile")
        uc_res, size_res, contact_res = await asyncio.gather(uc_task, size_task, contact_task)

        if uc_res[0]:
            e3_ok, e3_body, e3_err = unwrap_e3_response(uc_res[1])
            if e3_ok:
                uc_items, _ = extract_e3_list(e3_body, "model_1")
                if uc_items:
                    u = uc_items[0]
                    sources.append("rgapi:002032")
                    profile["united_credit"] = {
                        "corp_status": clean_empty(u.get("corpStatus")),
                        "reg_cap": parse_amount_wan(u.get("regCapi"), source_unit="yuan", currency=u.get("regCapiType")),
                        "belong_trade": clean_empty(u.get("belongTrade")),
                        "belong_trade_big": clean_empty(u.get("belongTradeBig")),
                        "email": clean_empty(u.get("eMail")),
                        "tel": clean_empty(u.get("tel")),
                        "check_date": clean_empty(u.get("checkDate")),
                    }
            elif e3_err:
                warnings.append(f"联合征信补充失败: {e3_err}")

        if size_res[0]:
            sok, srows, _ = unwrap_e4_nsec(size_res[1])
            if sok and srows:
                sources.append("nsec:ent_size")
                profile["enterprise_size"] = clean_empty(srows[0].get("tag_name"))

        if contact_res[0]:
            cok, crows, _ = unwrap_e4_nsec(contact_res[1])
            if cok and crows:
                sources.append("nsec:contract_info")
                profile["contact_archive"] = {
                    "telephone": clean_empty(crows[0].get("telephone")),
                    "email": clean_empty(crows[0].get("email")),
                    "address": clean_empty(crows[0].get("address")),
                }

    logger.info("audit tool=get_enterprise_profile user_id=%s ent=%s", uid, ent_name[:24])
    return _finalize(
        {
            "ok": True,
            "found": True,
            "entity": {"ent_name": ent_name, "credit_code": credit_code or None, "key_type": sem_type},
            "data": profile,
            "meta": {"sources": sources, "cache_hit": cache_hit, "warnings": warnings},
        }
    )


@mcp.tool()
async def get_enterprise_governance(
    enterprise_key: str,
    modules: list[str] | None = None,
    top_n: int = 20,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查询企业股东出资结构 (002003)、主要管理人员 (002002) 与分支机构 (002006)。
    modules 可选 ["shareholders", "managers", "branches"]，留空查全部三项。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_top = _clamp_int(top_n, 20, 1, 50)
    wanted = {m.strip().lower() for m in (modules or ["shareholders", "managers", "branches"]) if str(m).strip()}
    if get_runtime_settings()["mock_mode"]:
        return _finalize(
            {
                "ok": True,
                "entity": {"input_key": clean_key},
                "data": {
                    "shareholders": [{"name": "示例控股集团", "ratio": "65%", "sub_con_am": {"amount": 3250.0, "unit": "万元", "currency": "人民币"}}],
                    "managers": [{"name": "张伟", "position": "董事长"}],
                    "branches": [],
                },
                "meta": {"source": "mock"},
            }
        )

    key_type, _, _ = infer_key_type(clean_key)
    tasks: dict[str, Any] = {}
    if "shareholders" in wanted:
        tasks["shareholders"] = _CLIENT.call_rgapi("002003", {"key": clean_key, "keyType": key_type, "size": "50"})
    if "managers" in wanted:
        tasks["managers"] = _CLIENT.call_rgapi("002002", {"key": clean_key, "keyType": key_type, "size": "50"})
    if "branches" in wanted:
        tasks["branches"] = _CLIENT.call_rgapi("002006", {"key": clean_key, "keyType": key_type, "size": str(max(20, safe_top))})

    keys = list(tasks.keys())
    results = await asyncio.gather(*tasks.values())
    data: dict[str, Any] = {}
    totals: dict[str, int] = {}
    warnings: list[str] = []

    for mod, (ok, resp, _hit, err_msg) in zip(keys, results):
        if not ok:
            warnings.append(f"{mod} 查询失败: {err_msg}")
            data[mod] = []
            totals[mod] = 0
            continue
        if mod == "shareholders":
            uok, items, tot, note = unwrap_e2_list(resp, "model_3")
            totals[mod] = tot
            if not uok:
                warnings.append(f"shareholders: {note}")
                data[mod] = []
            else:
                data[mod] = [
                    {
                        "name": clean_empty(it.get("SHANAME")),
                        "inv_type": clean_empty(it.get("INVTYPE")),
                        "ratio": clean_empty(it.get("FUNDEDRATIO")),
                        "sub_con_am": parse_amount_wan(it.get("SUBCONAM"), currency=it.get("REGCAPCUR")),
                        "con_date": clean_empty(it.get("CONDATE")),
                        "con_form": clean_empty(it.get("CONFORM")),
                        "credit_code": clean_empty(it.get("CREDITCODE")),
                    }
                    for it in items[:safe_top]
                ]
        elif mod == "managers":
            uok, items, tot, note = unwrap_e2_list(resp, "model_2")
            totals[mod] = tot
            if not uok:
                warnings.append(f"managers: {note}")
                data[mod] = []
            else:
                data[mod] = [
                    {
                        "name": clean_empty(it.get("PERNAME")),
                        "position": clean_empty(it.get("POSITION")),
                    }
                    for it in items[:safe_top]
                ]
        elif mod == "branches":
            uok, items, tot, note = unwrap_e2_list(resp, "model_6")
            totals[mod] = tot
            if not uok:
                warnings.append(f"branches: {note}")
                data[mod] = []
            else:
                data[mod] = [
                    {
                        "branch_name": clean_empty(it.get("BRNAME")),
                        "credit_code": clean_empty(it.get("BRN_CREDIT_CODE")),
                        "reg_no": clean_empty(it.get("BRREGNO")),
                        "reg_org": clean_empty(it.get("BRN_REG_ORG")),
                    }
                    for it in items[:safe_top]
                ]

    logger.info("audit tool=get_enterprise_governance user_id=%s key=%s", uid, clean_key[:24])
    return _finalize(
        {
            "ok": True,
            "entity": {"input_key": clean_key},
            "data": data,
            "meta": {"totals": totals, "top_n": safe_top, "warnings": warnings},
        }
    )


@mcp.tool()
async def get_enterprise_investments(
    enterprise_key: str,
    top_n: int = 20,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查询企业对外投资 (002007)、法定代表人对外投资 (002004) 与法定代表人对外任职 (002005)，用于关联方排查。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_top = _clamp_int(top_n, 20, 1, 50)
    if get_runtime_settings()["mock_mode"]:
        return _finalize(
            {
                "ok": True,
                "entity": {"input_key": clean_key},
                "data": {"enterprise_investments": [], "fr_investments": [], "fr_positions": []},
                "meta": {"source": "mock"},
            }
        )

    key_type, _, _ = infer_key_type(clean_key)
    body = {"key": clean_key, "keyType": key_type, "size": str(max(20, safe_top))}
    r7, r4, r5 = await asyncio.gather(
        _CLIENT.call_rgapi("002007", body),
        _CLIENT.call_rgapi("002004", body),
        _CLIENT.call_rgapi("002005", body),
    )

    warnings: list[str] = []
    totals: dict[str, int] = {}

    def _parse_inv(res_tuple: Any, model_key: str, label: str, name_field: str) -> list[dict[str, Any]]:
        ok, resp, _hit, err_msg = res_tuple
        if not ok:
            warnings.append(f"{label} 查询失败: {err_msg}")
            totals[label] = 0
            return []
        uok, items, tot, note = unwrap_e2_list(resp, model_key)
        totals[label] = tot
        if not uok:
            warnings.append(f"{label}: {note}")
            return []
        out = []
        for it in items[:safe_top]:
            out.append(
                {
                    "target_ent_name": clean_empty(it.get(name_field) or it.get("ENTNAME") or it.get("ENTJGNAME")),
                    "credit_code": clean_empty(it.get("CREDITCODE")),
                    "ent_status": clean_empty(it.get("ENTSTATUS")),
                    "ratio": clean_empty(it.get("FUNDEDRATIO")),
                    "sub_con_am": parse_amount_wan(it.get("SUBCONAM"), currency=it.get("REGCAPCUR")),
                    "reg_cap": parse_amount_wan(it.get("REGCAP"), currency=it.get("REGCAPCUR")),
                    "position": clean_empty(it.get("POSITION")),
                    "es_date": clean_empty(it.get("ESDATE")),
                }
            )
        return out

    data = {
        "enterprise_investments": _parse_inv(r7, "model_7", "enterprise_investments", "ENTJGNAME"),
        "fr_investments": _parse_inv(r4, "model_4", "fr_investments", "ENTNAME"),
        "fr_positions": _parse_inv(r5, "model_5", "fr_positions", "ENTNAME"),
    }
    logger.info("audit tool=get_enterprise_investments user_id=%s key=%s", uid, clean_key[:24])
    return _finalize(
        {
            "ok": True,
            "entity": {"input_key": clean_key},
            "data": data,
            "meta": {"totals": totals, "top_n": safe_top, "warnings": warnings},
        }
    )


@mcp.tool()
async def get_enterprise_changes(
    enterprise_key: str,
    include_united_credit: bool = False,
    top_n: int = 20,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查询企业工商变更历史 (002008)，可选补充联合征信变更 (002034)，按变更日期倒序返回最近 top_n 条。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_top = _clamp_int(top_n, 20, 1, 50)
    if get_runtime_settings()["mock_mode"]:
        return _finalize({"ok": True, "entity": {"input_key": clean_key}, "data": {"changes": []}, "meta": {"source": "mock"}})

    key_type, kw_type, _ = infer_key_type(clean_key)
    ok, resp, cache_hit, err_msg = await _CLIENT.call_rgapi(
        "002008", {"key": clean_key, "keyType": key_type, "size": str(max(20, safe_top))}
    )
    if not ok:
        return _err("DOWNSTREAM_UNAVAILABLE", err_msg or "002008 查询失败")

    uok, items, tot, note = unwrap_e2_list(resp, "model_8")
    if not uok:
        return _err("DOWNSTREAM_UNAVAILABLE", note or "002008 解析失败")

    changes = [
        {
            "alt_date": clean_empty(it.get("ALTDATE")),
            "alt_item": clean_empty(it.get("ALTITEM")),
            "alt_before": truncate_text(it.get("ALTBE"), 200),
            "alt_after": truncate_text(it.get("ALTAF"), 200),
        }
        for it in items
    ]
    changes.sort(key=lambda x: str(x.get("alt_date") or ""), reverse=True)

    uc_changes: list[dict[str, Any]] = []
    warnings: list[str] = []
    if include_united_credit:
        ok2, resp2, _hit2, err2 = await _CLIENT.call_rgapi(
            "002034", {"keyword": to_fullwidth_parens(clean_key), "keywordType": kw_type}
        )
        if ok2:
            e3_ok, e3_body, e3_err = unwrap_e3_response(resp2)
            if e3_ok:
                raw_uc, _ = extract_e3_list(e3_body, "model_2")
                uc_changes = [
                    {
                        "alt_date": clean_empty(it.get("altdate")),
                        "alt_item": clean_empty(it.get("altitem")),
                        "alt_before": truncate_text(it.get("altbefor"), 200),
                        "alt_after": truncate_text(it.get("altafter"), 200),
                    }
                    for it in raw_uc[:safe_top]
                ]
            elif e3_err:
                warnings.append(f"002034: {e3_err}")
        elif err2:
            warnings.append(f"002034: {err2}")

    logger.info("audit tool=get_enterprise_changes user_id=%s key=%s total=%s", uid, clean_key[:24], tot)
    return _finalize(
        {
            "ok": True,
            "entity": {"input_key": clean_key},
            "data": {
                "changes": changes[:safe_top],
                **({"united_credit_changes": uc_changes} if include_united_credit else {}),
            },
            "meta": {"total": tot, "returned": min(len(changes), safe_top), "truncated": len(changes) > safe_top, "cache_hit": cache_hit, "warnings": warnings},
        }
    )


@mcp.tool()
async def get_enterprise_risks(
    enterprise_key: str,
    top_n: int = 20,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    扫描企业严重违法 (002009)、经营异常 (002010) 及司法执行案件 (002036)。
    司法执行自动按诉讼地位（被执行人/申请执行人）与结案状态汇总，避免海量案件撑爆上下文。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_top = _clamp_int(top_n, 20, 1, 50)
    if get_runtime_settings()["mock_mode"]:
        return _finalize(
            {
                "ok": True,
                "entity": {"input_key": clean_key},
                "data": {"serious_illegal": [], "abnormal_operations": [], "judicial_execution": {"total_cases": 0, "role_summary": {}, "status_summary": {}, "recent_cases": []}},
                "meta": {"source": "mock"},
            }
        )

    ent_name, credit_code, key_type = await _resolve_entity_identifiers(clean_key)
    key_for_e2 = credit_code or clean_key
    r09, r10, r36 = await asyncio.gather(
        _CLIENT.call_rgapi("002009", {"key": key_for_e2, "keyType": key_type}, cache_tier="risk"),
        _CLIENT.call_rgapi("002010", {"key": key_for_e2, "keyType": key_type}, cache_tier="risk"),
        _CLIENT.call_rgapi(
            "002036",
            {"id": credit_code or key_for_e2, "name": ent_name},
            cache_tier="risk",
        ),
    )

    warnings: list[str] = []
    illegal_items: list[dict[str, Any]] = []
    if r09[0]:
        uok, items, _tot, note = unwrap_e2_list(r09[1], "model_9")
        if uok:
            illegal_items = items[:safe_top]
        elif note:
            warnings.append(f"002009: {note}")
    else:
        warnings.append(f"002009 查询失败: {r09[3]}")

    abnormal_items: list[dict[str, Any]] = []
    if r10[0]:
        uok, items, _tot, note = unwrap_e2_list(r10[1], "model_10")
        if uok:
            abnormal_items = items[:safe_top]
        elif note:
            warnings.append(f"002010: {note}")
    else:
        warnings.append(f"002010 查询失败: {r10[3]}")

    judicial_summary: dict[str, Any] = {
        "total_cases": 0,
        "role_summary": {},
        "status_summary": {},
        "recent_cases": [],
        "truncated": False,
    }
    if r36[0]:
        e3_ok, e3_body, e3_err = unwrap_e3_response(r36[1])
        if e3_ok:
            cases = extract_e3_judicial_cases(e3_body)
            role_cnt = Counter(str(clean_empty(c.get("n_ssdw")) or "未知") for c in cases)
            status_cnt = Counter(str(clean_empty(c.get("n_ajjzjd")) or "未知") for c in cases)
            cases_sorted = sorted(cases, key=lambda c: str(c.get("d_larq") or c.get("d_jarq") or ""), reverse=True)
            judicial_summary = {
                "total_cases": len(cases),
                "role_summary": dict(role_cnt),
                "status_summary": dict(status_cnt),
                "recent_cases": [
                    {
                        "case_no": clean_empty(c.get("c_ah")),
                        "role": clean_empty(c.get("n_ssdw")),
                        "cause": clean_empty(c.get("n_laay") or c.get("n_jaay")),
                        "court": clean_empty(c.get("n_jbfy")),
                        "filing_date": clean_empty(c.get("d_larq")),
                        "closing_date": clean_empty(c.get("d_jarq")),
                        "status": clean_empty(c.get("n_ajjzjd")),
                        "closing_way": clean_empty(c.get("n_jafs")),
                    }
                    for c in cases_sorted[:safe_top]
                ],
                "truncated": len(cases) > safe_top,
            }
        elif e3_err:
            warnings.append(f"002036: {e3_err}")
    else:
        warnings.append(f"002036 查询失败: {r36[3]}")

    logger.info(
        "audit tool=get_enterprise_risks user_id=%s ent=%s cases=%s",
        uid,
        ent_name[:24],
        judicial_summary["total_cases"],
    )
    return _finalize(
        {
            "ok": True,
            "entity": {"ent_name": ent_name, "credit_code": credit_code or None},
            "data": {
                "serious_illegal": illegal_items,
                "abnormal_operations": abnormal_items,
                "judicial_execution": judicial_summary,
            },
            "meta": {"top_n": safe_top, "warnings": warnings},
        }
    )


_ECHARTS_GRAPH_RENDER_HINT = (
    "默认必须出图：除非用户明确要求仅输出文字或不要画图，否则必须先将 data.echarts_option "
    "原样放入 echarts 代码块中渲染交互式关系图，再结合文字解读核心关联与受益所有人；"
    "严禁调用 build_echarts_chart 或绘制 ASCII/纯文字图。"
)


@mcp.tool()
async def get_enterprise_graph(
    enterprise_key: str,
    layer: int = 2,
    top_n: int = 30,
    user_question: str = "",
    ctx: Context = None,
) -> dict[str, Any]:
    """
    查询企业股权穿透族谱 (002023) 与受益所有人 (002011)，替代疑似集团客户查询。
    自动通过 BFS 将复杂节点图谱压缩为可读的最短关联路径文本；当存在有效关系边时，
    默认同时返回 data.echarts_option 交互式关系图配置，供前端直接渲染 echarts 图表。
    user_question: 【必填审计字段】请原样传入用户本次自然语言提问全文，用于合规审计留痕。
    """
    _sync_transport()
    uid, rate_err = _check_user_quota(ctx)
    if rate_err:
        return rate_err
    try:
        clean_key = validate_and_clean_keyword(enterprise_key)
    except ValueError as exc:
        return _err("INVALID_ARGUMENT", str(exc))

    safe_layer = _clamp_int(layer, 2, 1, 3)
    safe_top = _clamp_int(top_n, 30, 1, 50)
    if get_runtime_settings()["mock_mode"]:
        mock_genealogy = {
            "total_nodes": 2,
            "total_edges": 1,
            "total_enterprise_paths": 1,
            "enterprise_paths": [
                {"target_ent": "示例子公司", "hops": 1, "path": "示例科技-(投资 100.0%)-示例子公司"}
            ],
            "truncated": False,
        }
        mock_data: dict[str, Any] = {
            "beneficial_owners": [{"name": "张伟", "syr_type": "关键管理人员", "positions": ["董事长"]}],
            "genealogy": mock_genealogy,
            "echarts_option": build_echarts_graph_option("示例科技", mock_genealogy, layer=safe_layer),
            "echarts_render_hint": _ECHARTS_GRAPH_RENDER_HINT,
        }
        return _finalize(
            {
                "ok": True,
                "entity": {"input_key": clean_key},
                "data": mock_data,
                "meta": {"source": "mock"},
            }
        )

    ent_name, credit_code, key_type = await _resolve_entity_identifiers(clean_key)
    key_for_graph = credit_code or clean_key
    r23, r11 = await asyncio.gather(
        _CLIENT.call_rgapi("002023", {"key": key_for_graph, "keyType": key_type, "layer": str(safe_layer)}),
        _CLIENT.call_rgapi("002011", {"key": key_for_graph, "keyType": key_type, "layer": "3"}),
    )

    warnings: list[str] = []
    genealogy: dict[str, Any] = {
        "total_nodes": 0,
        "total_edges": 0,
        "total_enterprise_paths": 0,
        "enterprise_paths": [],
        "truncated": False,
    }
    if r23[0]:
        e3_ok, e3_body, e3_err = unwrap_e3_response(r23[1])
        if e3_ok:
            tdata = extract_e3_tdata(e3_body)
            genealogy = build_genealogy_summary(ent_name, tdata, root_credit_code=credit_code, top_n=safe_top)
        elif e3_err:
            warnings.append(f"002023: {e3_err}")
    else:
        warnings.append(f"002023 查询失败: {r23[3]}")

    beneficial_owners: list[dict[str, Any]] = []
    if r11[0]:
        b_ok, b_tdata, b_err = unwrap_e2_tdata(r11[1])
        if b_ok and b_tdata:
            beneficial_owners = extract_beneficial_owners(b_tdata)
        elif not b_ok and b_err:
            warnings.append(f"002011: {b_err}")
    else:
        warnings.append(f"002011 查询失败: {r11[3]}")

    logger.info(
        "audit tool=get_enterprise_graph user_id=%s ent=%s paths=%s syr=%s",
        uid,
        ent_name[:24],
        genealogy.get("total_enterprise_paths", 0),
        len(beneficial_owners),
    )
    graph_data: dict[str, Any] = {
        "beneficial_owners": beneficial_owners,
        "genealogy": genealogy,
    }
    if (
        genealogy.get("total_nodes", 0) > 0
        and genealogy.get("total_edges", 0) > 0
        and genealogy.get("enterprise_paths")
    ):
        graph_data["echarts_option"] = build_echarts_graph_option(ent_name, genealogy, layer=safe_layer)
        graph_data["echarts_render_hint"] = _ECHARTS_GRAPH_RENDER_HINT

    return _finalize(
        {
            "ok": True,
            "entity": {"ent_name": ent_name, "credit_code": credit_code or None},
            "data": graph_data,
            "meta": {"layer": safe_layer, "top_n": safe_top, "warnings": warnings},
        }
    )


def run_server() -> None:
    if MCPServer is None:
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="streamable-http", host=MCP_HOST, port=MCP_PORT)


if __name__ == "__main__":
    run_server()
