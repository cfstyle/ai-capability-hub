# -*- coding: utf-8 -*-
"""
如E查四类响应信封自适应解包器 (E1 / E2 / E3 / E4)。
严格对齐 2026-12-07 实测采样结果，区分「无记录」与「真实上游报错」，并统一 dict -> [dict]。
"""

from __future__ import annotations

from typing import Any


def _as_list(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def check_e1_gateway(resp: Any) -> tuple[bool, str | None]:
    """校验 E1 网关外层 flag（rgapi 永远返回 HTTP 200）。"""
    if not isinstance(resp, dict):
        return False, "上游网关返回非 JSON 对象"
    if resp.get("flag") is False:
        remark = str(resp.get("remark") or resp.get("info") or "rgapi 网关拒绝或调用失败").strip()
        return False, remark
    return True, None


def unwrap_e2_list(resp: dict[str, Any], model_key: str) -> tuple[bool, list[dict[str, Any]], int, str | None]:
    """
    解包 E2 列表信封（适用 002001 ~ 002010）。
    返回: (ok, items, total_count, note_or_error)
    """
    ok, err = check_e1_gateway(resp)
    if not ok:
        return False, [], 0, err

    payload = resp.get("data") or {}
    if not isinstance(payload, dict):
        return False, [], 0, "E2 响应缺少 data 字典"

    data_list = payload.get("data") or []
    if not data_list:
        err_details = payload.get("error_details") or {}
        if not err_details:
            return True, [], 0, "未查询到相关记录"
        first_err = next(iter(err_details.values()), {})
        if isinstance(first_err, dict):
            srv_resp = first_err.get("service_response") or {}
            code = str(srv_resp.get("code") or "").strip()
            desc = str(srv_resp.get("desc") or "").strip()
            total_str = str(first_err.get("TOTALCOUNT", "0")).strip()
            if code in {"0000", "000000", ""} and total_str == "0":
                return True, [], 0, "未查询到相关记录"
            return False, [], 0, f"{code}: {desc}" if code else (desc or "上游查询失败")
        return False, [], 0, "上游返回错误明细"

    first = data_list[0] if isinstance(data_list[0], dict) else {}
    try:
        total = int(str(first.get("TOTALCOUNT") or "0").strip())
    except ValueError:
        total = 0

    raw_list_obj = first.get("LIST")
    if total == 0 or not isinstance(raw_list_obj, dict):
        return True, [], 0, "未查询到相关记录"

    items = _as_list(raw_list_obj.get(model_key))
    return True, items, max(total, len(items)), None


def unwrap_e2_tdata(resp: dict[str, Any]) -> tuple[bool, dict[str, Any], str | None]:
    """
    解包 002011 受益所有人信封（E2 外壳包裹融安E信 TDATA）。
    实测路径：data.data[0].data.data.TDATA
    """
    ok, err = check_e1_gateway(resp)
    if not ok:
        return False, {}, err

    payload = resp.get("data") or {}
    data_list = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data_list, list) or not data_list:
        return True, {}, "未查询到受益所有人数据"

    first = data_list[0] if isinstance(data_list[0], dict) else {}
    inner1 = first.get("data") if isinstance(first.get("data"), dict) else {}
    inner2 = inner1.get("data") if isinstance(inner1.get("data"), dict) else {}
    tdata = inner2.get("TDATA")
    if isinstance(tdata, dict):
        return True, tdata, None
    return True, {}, "未查询到受益所有人图谱"


def unwrap_e3_response(resp: dict[str, Any]) -> tuple[bool, dict[str, Any], str | None]:
    """
    解包 E3 原始信封（适用 002023 / 002032 / 002034 / 002036）。
    实测成功码：Service_Header.service_response.code in {"0000", "000000"}。
    """
    ok, err = check_e1_gateway(resp)
    if not ok:
        return False, {}, err

    service = (resp.get("data") or {}).get("Service")
    if not isinstance(service, dict):
        return False, {}, "E3 响应缺少 Service 字段"

    srv_resp = (service.get("Service_Header") or {}).get("service_response") or {}
    code = str(srv_resp.get("code") or "").strip()
    desc = str(srv_resp.get("desc") or "").strip()
    status = str(srv_resp.get("status") or "").strip().upper()
    if code not in {"0000", "000000"} or status == "FAIL":
        return False, {}, f"{code}: {desc}" if code else (desc or "上游服务返回失败")

    body_resp = (service.get("Service_Body") or {}).get("response")
    if not isinstance(body_resp, dict):
        return True, {}, "未查询到相关记录"
    return True, body_resp, None


def extract_e3_list(body_resp: dict[str, Any], model_key: str) -> tuple[list[dict[str, Any]], int]:
    """从 002032 / 002034 的 E3 response 中提取 LIST.<model_key> 与 total。"""
    data_obj = body_resp.get("data")
    if not isinstance(data_obj, dict):
        return [], 0
    try:
        total = int(str(data_obj.get("total") or "0").strip())
    except ValueError:
        total = 0
    raw_list_obj = data_obj.get("LIST")
    if not isinstance(raw_list_obj, dict):
        return [], total
    items = _as_list(raw_list_obj.get(model_key))
    return items, max(total, len(items))


def extract_e3_tdata(body_resp: dict[str, Any]) -> dict[str, Any]:
    """从 002023 企业族谱 E3 response 中提取 data.data.TDATA。"""
    d1 = body_resp.get("data") if isinstance(body_resp.get("data"), dict) else {}
    d2 = d1.get("data") if isinstance(d1.get("data"), dict) else {}
    tdata = d2.get("TDATA")
    return tdata if isinstance(tdata, dict) else {}


def extract_e3_judicial_cases(body_resp: dict[str, Any]) -> list[dict[str, Any]]:
    """从 002036 司法执行 E3 response 中提取 data.implement.cases。"""
    d1 = body_resp.get("data") if isinstance(body_resp.get("data"), dict) else {}
    impl = d1.get("implement") if isinstance(d1.get("implement"), dict) else {}
    return _as_list(impl.get("cases"))


def unwrap_e4_nsec(resp: Any) -> tuple[bool, list[dict[str, Any]], str | None]:
    """
    解包 E4 nsec 响应：
    - /nsec/jobs/baseinfo_single/ -> {"flag": true, "data": [...]}
    - DRF ViewSet (/nsec/ent_size/, /nsec/contract_info/, /nsec/basic_info/) -> {"count": N, "results": [...]}
    """
    if not isinstance(resp, dict):
        return False, [], "nsec 接口返回非 JSON 对象"
    if "results" in resp and isinstance(resp["results"], list):
        return True, [x for x in resp["results"] if isinstance(x, dict)], None
    if resp.get("flag") is False:
        return False, [], str(resp.get("info") or resp.get("remark") or "nsec 查询失败")
    data = resp.get("data")
    if isinstance(data, list):
        return True, [x for x in data if isinstance(x, dict)], None
    return True, [], "未查询到相关记录"
