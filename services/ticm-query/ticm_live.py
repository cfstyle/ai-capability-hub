# -*- coding: utf-8 -*-
"""原厂 TICM 无数据库依赖实时客户端（双层 SM3 签名 + 8 模块分页 + 契约护栏）。

严格对齐 src_new/core.py 实证契约：
- 双层 SM3：Sign = SM3(UTF8(sign_key) + hex_lower(SM3(UTF8(token + signed_request))))
- 优先 OpenSSL hashlib.new("sm3")，缺失时自动回退纯 Python GB/T 32905 实现（零外部国密库依赖）
- 严禁在异常、日志或返回值中泄露 Token、密码、SignKey 或完整 URL
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import date, timedelta
from typing import Any
from urllib.parse import unquote, urlencode

try:
    import httpx
except ImportError:  # pragma: no cover - 离线单元测试允许无 httpx
    httpx = None

from calibers import MODULE_LABELS, validate_date

LOG = logging.getLogger("ticm_query.live")

# ---------------------------------------------------------------- 模块地址与分页契约
MODULES: dict[str, dict[str, Any]] = {
    "bond_trade": {
        "path": "/ticm/cloudOffice/tmCustomColumns/sql",
        "module_id": "930828277449060352",
        "businessno": "BOND_0202",
        "page_size": 100,
        "fallback_page_size": 25,
        "system_type": "FRONT-TICM-PC",
        "kind": "range",
    },
    "voucher": {
        "path": "/ticm/cloudOffice/tmCustomColumns/sql",
        "module_id": "778994194553057280",
        "businessno": "050107",
        "page_size": 100,
        "fallback_page_size": 25,
        "system_type": "FRONT-TICM-PC",
        "kind": "range",
    },
    "ledger": {
        "path": "/ticm/cloudOffice/tmCustomColumns/sql",
        "module_id": "786686066617995264",
        "businessno": "FN_1004",
        "page_size": 100,
        "fallback_page_size": 25,
        "system_type": "FRONT-TICM-PC",
        "kind": "range",
    },
    "bond_invest": {
        "path": "/ticm/cloudReport/bond/investDetail/query",
        "page_size": 100,
        "fallback_page_size": 20,
        "system_type": "STATISTICS-PC",
        "kind": "snapshot",
    },
    "other_invest": {
        "path": "/ticm/cloudReport/inv/otherInvestmentDetail/query",
        "page_size": 100,
        "fallback_page_size": 20,
        "system_type": "STATISTICS-PC",
        "kind": "snapshot",
    },
    "bond_sell_detail": {
        "path": "/ticm/cloudReport/bond/bondSellDetail/query",
        "page_size": 100,
        "fallback_page_size": 20,
        "system_type": "STATISTICS-PC",
        "kind": "range",
    },
    "accrual": {
        "path": "/ticm/cloudOffice/tmCustomColumns/sql",
        "module_id": "934404408191799296",
        "businessno": "BOND_0222",
        # 实测锁死：无排序时跨页重复，必须 25 条/页 + ID 升序
        "page_size": 25,
        "sort": "ID",
        "direction": "asc",
        "system_type": "FRONT-TICM-PC",
        "kind": "range",
    },
    "valuation": {
        "path": "/ticm/cloudOffice/tmCustomColumns/sql",
        "module_id": "933036173911449600",
        "businessno": "BOND_0221",
        "page_size": 100,
        "fallback_page_size": 25,
        "system_type": "FRONT-TICM-PC",
        "kind": "range",
    },
}

_EMPTY_DATA_POLICIES: dict[str, dict[str, Any]] = {
    "other_invest": {
        "allow_null_data": True,
        "accept_messages": ["其他投资明细表查询"],
    }
}

# ---------------------------------------------------------------- 异常与脱敏
class TICMError(RuntimeError):
    def __init__(self, message: str, error_code: str = "TICM_ERROR", diagnostic: dict[str, Any] | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.diagnostic = diagnostic


class TICMAuthError(TICMError):
    def __init__(self, message: str, diagnostic: dict[str, Any] | None = None):
        super().__init__(message, error_code="AUTH_REQUIRED", diagnostic=diagnostic)


_SENSITIVE_TOKEN = re.compile(r"[0-9A-Za-z_\-]{12,}")
_SENSITIVE_DIGITS = re.compile(r"\d{8,}")


def _mask_token(match: re.Match[str]) -> str:
    word = match.group(0)
    return "***" if sum(ch.isdigit() for ch in word) >= 4 else word


def sanitize_message(value: Any, limit: int = 180) -> str:
    if value is None:
        return ""
    if isinstance(value, BaseException):
        value = str(value)
    text = " ".join(str(value).split())
    text = _SENSITIVE_TOKEN.sub(_mask_token, text)
    text = _SENSITIVE_DIGITS.sub("***", text)
    if limit and len(text) > limit:
        text = text[:limit] + "...(截断)"
    return text


def compact_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------- 纯 Python + OpenSSL SM3
_SM3_IV = (
    0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
    0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
)
_MASK32 = 0xFFFFFFFF


def _rotl(v: int, n: int) -> int:
    n %= 32
    return ((v << n) | (v >> (32 - n))) & _MASK32 if n else v & _MASK32


def _sm3_p0(v: int) -> int:
    return v ^ _rotl(v, 9) ^ _rotl(v, 17)


def _sm3_p1(v: int) -> int:
    return v ^ _rotl(v, 15) ^ _rotl(v, 23)


def sm3_pure(data: bytes) -> str:
    """纯 Python GB/T 32905 SM3 摘要（64 位小写 hex）。"""
    buf = bytearray(data)
    bit_len = len(buf) * 8
    buf.append(0x80)
    buf.extend(b"\x00" * ((56 - len(buf) % 64) % 64))
    buf.extend(bit_len.to_bytes(8, "big"))
    state = list(_SM3_IV)
    for start in range(0, len(buf), 64):
        block = buf[start:start + 64]
        w = [int.from_bytes(block[i:i + 4], "big") for i in range(0, 64, 4)]
        for j in range(16, 68):
            w.append(
                (_sm3_p1(w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15))
                 ^ _rotl(w[j - 13], 7) ^ w[j - 6]) & _MASK32
            )
        w1 = [w[j] ^ w[j + 4] for j in range(64)]
        a, b, c, d, e, f, g, h = state
        for j in range(64):
            tj = 0x79CC4519 if j < 16 else 0x7A879D8A
            ss1 = _rotl((_rotl(a, 12) + e + _rotl(tj, j)) & _MASK32, 7)
            ss2 = ss1 ^ _rotl(a, 12)
            ff = a ^ b ^ c if j < 16 else (a & b) | (a & c) | (b & c)
            gg = e ^ f ^ g if j < 16 else (e & f) | ((~e) & g)
            tt1 = (ff + d + ss2 + w1[j]) & _MASK32
            tt2 = (gg + h + ss1 + w[j]) & _MASK32
            d, c, b, a = c, _rotl(b, 9), a, tt1
            h, g, f, e = g, _rotl(f, 19), e, _sm3_p0(tt2)
        state = [(x ^ y) & _MASK32 for x, y in zip(state, (a, b, c, d, e, f, g, h))]
    return "".join(f"{x:08x}" for x in state)


def sm3_hex(data: bytes) -> str:
    try:
        return hashlib.new("sm3", data).hexdigest()
    except (ValueError, TypeError):
        return sm3_pure(data)


def _get_sign_params(path_with_query: str) -> dict[str, str]:
    query = path_with_query.split("?", 1)[-1] if "?" in path_with_query else ""
    values: dict[str, str] = {}
    for match in re.finditer(r"([^?&=]+)=([^?&=]*)", query):
        values[unquote(match.group(1))] = unquote(match.group(2))
    return values


def compute_ticm_sign(
    sign_key: str,
    method: str,
    path_with_query: str,
    body_bytes: bytes = b"",
    token: str = "",
    timestamp: str | int | None = None,
) -> str:
    """原厂双层 SM3 签名（非 HMAC-SM3）。"""
    if not isinstance(sign_key, str) or not sign_key:
        raise TICMAuthError("缺少原厂 TICM 签名密钥（NEW_TICM_SIGN_KEY）")
    method_u = method.upper()
    if method_u == "GET":
        signed_request = compact_dumps(dict(sorted(_get_sign_params(path_with_query).items())))
    elif body_bytes:
        signed_request = body_bytes.decode("utf-8")
    else:
        if timestamp is None:
            raise TICMError("无请求体 POST 缺少 _t 时间戳", error_code="INVALID_REQUEST")
        signed_request = compact_dumps({"_t": str(timestamp)})
    inner = sm3_hex(((token or "") + signed_request).encode("utf-8"))
    return sm3_hex(sign_key.encode("utf-8") + inner.encode("ascii"))


# ---------------------------------------------------------------- 分页解析与契约校验
def page_records(obj: Any, module: str | None = None, page_no: int | None = None) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    if not isinstance(obj, dict):
        raise TICMError("响应不是 JSON 对象", error_code="INVALID_RESPONSE")
    if obj.get("code") != "000":
        raise TICMError(
            "API 业务失败: " + (sanitize_message(obj.get("message"), 150) or "invalid response"),
            error_code="BUSINESS_ERROR",
        )
    if "data" not in obj:
        raise TICMError("响应缺少 data 字段", error_code="INVALID_RESPONSE")
    data = obj.get("data")
    if data is None:
        return _handle_empty_data(obj, module, page_no)
    if not isinstance(data, dict):
        raise TICMError("data 必须是对象，实际为 " + type(data).__name__, error_code="INVALID_RESPONSE")
    page = data.get("pageInfo", data)
    if not isinstance(page, dict) or not isinstance(page.get("list"), list):
        raise TICMError("未识别到 list 分页数据", error_code="INVALID_RESPONSE")
    records = page["list"]
    if not all(isinstance(x, dict) for x in records):
        raise TICMError("分页记录包含非对象项", error_code="INVALID_RESPONSE")
    total = page.get("total")
    if total is None:
        raise TICMError("分页结果缺少 total", error_code="INVALID_RESPONSE")
    try:
        total_int = int(total)
    except (ValueError, TypeError):
        raise TICMError("total 不是有效整数", error_code="INVALID_RESPONSE")
    if total_int < 0:
        raise TICMError("total 为负数", error_code="INVALID_RESPONSE")
    return records, total_int, page


def _handle_empty_data(obj: dict[str, Any], module: str | None, page_no: int | None) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    policy = _EMPTY_DATA_POLICIES.get(module or "")
    if not policy or not policy.get("allow_null_data"):
        raise TICMError(f"data 为 null；模块 {module or '-'} 未获准把 null 视为空数据", error_code="INVALID_RESPONSE")
    if page_no is not None and int(page_no) != 1:
        raise TICMError(f"第 {page_no} 页返回 data=null，与分页契约不符", error_code="PAGINATION_INCONSISTENT")
    accept = [str(x).strip() for x in (policy.get("accept_messages") or []) if str(x).strip()]
    msg = obj.get("message")
    msg_clean = msg.strip() if isinstance(msg, str) else ""
    if accept and msg_clean not in accept:
        raise TICMError("data=null 的响应 message 不在已确认契约内", error_code="INVALID_RESPONSE")
    return [], 0, {"emptyDataAdopted": True, "module": module, "message": sanitize_message(msg_clean, 60)}


def build_payload(
    module: str,
    *,
    org_ids: list[str],
    start_date: str,
    end_date: str,
    page_no: int = 1,
    page_size: int | None = None,
    bond_code: str = "",
) -> dict[str, Any]:
    if module not in MODULES:
        raise TICMError(f"未知 TICM 模块: {module}", error_code="INVALID_REQUEST")
    if not org_ids:
        raise TICMAuthError("未配置授权机构白名单 NEW_TICM_ORG_IDS，拒绝全机构查询")
    spec = MODULES[module]
    page = {"pageNo": int(page_no), "pageSize": int(page_size or spec["page_size"])}

    if module == "bond_trade":
        return {
            "params": {
                "ownedModuleid": spec["module_id"], "ccid": "", "businessno": spec["businessno"],
                "DEAL_DATE": [start_date, end_date], "DEAL_NO": "", "PORTFOLIO_ID": "",
                "DIRECTION": "", "TRADE_NO": "", "ISSUE_SCOPE": "",
                "BOND_CODE": bond_code, "CP_NAME": "", "NOMINAL_AMT": [],
                "SETTLE_DATE": [], "MTY_YIELD": [], "SPPI_INVEST_TYPE": "",
                "SPPI_BUSI_MODE": "", "BOND_SECEND_CLASSIFY": "", "OP_DEALER": "",
                "USERNAME": "", "ORGID": org_ids, "ISSUER_NAME": "", "EFFECTFLAG": "E",
            },
            "opType": "2",
            "page": dict(page, sort=None, direction=None),
        }
    if module == "voucher":
        return {
            "params": {
                "ownedModuleid": spec["module_id"], "ccid": "", "businessno": spec["businessno"],
                "accountdate": [start_date, end_date], "orgid": org_ids, "frseqid": "",
                "businessnolist": "", "businessid": "", "busiseqno": "", "rtranuser": "",
            },
            "page": dict(page, sort=None, direction=None),
        }
    if module == "ledger":
        return {
            "params": {
                "ownedModuleid": spec["module_id"], "ccid": "", "businessno": spec["businessno"],
                "accountdate": [start_date, end_date], "ORGID": org_ids, "subject": "", "ccy": "",
                "damount": [], "camount": [], "rtranuser": "", "flag": "",
                "busiseqno": "", "businessnolist": "", "businessid": "",
            },
            "page": dict(page, sort=None, direction=None),
        }
    if module == "bond_invest":
        return {
            "data": {
                "bondNature": "", "bondCode": bond_code, "bondName": "", "issuername": "",
                "queryDate": end_date, "tradeDateStart": "", "tradeDateEnd": "",
                "orgIdList": org_ids, "issueScope": "", "maturityDateStart": "",
                "maturityDateEnd": "", "financialAssetClassification": "",
                "counterparty": "", "portfolioId": "", "faceValueStart": "",
                "faceValueEnd": "", "businessNo": "", "opBank": "",
            },
            "page": page,
        }
    if module == "other_invest":
        return {
            "otherInvestmentDetail": {
                "businessno": "STATISTICS_INV", "queryDate": end_date,
                "orgIdList": org_ids, "portfolioName": "", "maturityFlag": "N",
                "businessNo": "", "productCode": bond_code, "productName": "", "businessType": "",
            },
            "page": page,
        }
    if module == "bond_sell_detail":
        return {
            "params": {
                "orgIdList": org_ids, "bondCode": bond_code, "bondName": "",
                "issueScope": "", "opBank": "", "dealNo": "", "dealNoBuy": "",
                "settleDate": [start_date, end_date],
            },
            "page": page,
        }
    if module in ("accrual", "valuation"):
        params: dict[str, Any] = {
            "ownedModuleid": spec["module_id"], "ccid": "", "businessno": spec["businessno"],
            "ACCRUAL_DATE": [start_date, end_date], "ACCRUAL_DETAIL_NO": "", "DEAL_NO": "",
            "ISSUE_SCOPE": "", "PORTFOLIO_ID": "", "BOND_NAME": "",
            "BOND_SECEND_CLASSIFY": "", "INVEST_TYPE": "", "ORGID": org_ids,
        }
        if module == "accrual":
            params.update({"BOND_CODE": bond_code, "IMPAIRMENT_STAGE": ""})
        else:
            params["BOND_MKT_CODE"] = bond_code
        return {
            "params": params,
            "page": dict(page, sort=spec.get("sort"), direction=spec.get("direction")),
        }
    raise TICMError(f"未实现的模块: {module}", error_code="INVALID_REQUEST")


# ---------------------------------------------------------------- 实时客户端
class LiveTICMClient:
    """原厂 TICM 实时客户端（动态配置读取 + 线程安全懒登录 + 自动重登一次 + 严格分页护栏）。"""

    def __init__(self) -> None:
        self.token: str = ""
        self._client: Any = None
        self._client_sig: tuple[Any, ...] | None = None
        self._lock = threading.RLock()

    @property
    def base_url(self) -> str:
        return (os.getenv("NEW_TICM_BASE_URL") or "").strip().rstrip("/")

    @property
    def userid(self) -> str:
        return (os.getenv("NEW_TICM_USERID") or "").strip()

    @property
    def password(self) -> str:
        return os.getenv("NEW_TICM_PASSWORD") or ""

    @property
    def sign_key(self) -> str:
        return os.getenv("NEW_TICM_SIGN_KEY") or ""

    @property
    def password_encoding(self) -> str:
        return (os.getenv("NEW_TICM_PASSWORD_ENCODING") or "base64").strip().lower()

    @property
    def org_ids(self) -> list[str]:
        raw_orgs = (os.getenv("NEW_TICM_ORG_IDS") or "").strip()
        return [x.strip() for x in raw_orgs.split(",") if x.strip()]

    @property
    def timeout(self) -> float:
        try:
            return float(os.getenv("TICM_TIMEOUT_SECONDS") or "30")
        except ValueError:
            return 30.0

    @property
    def max_live_days(self) -> int:
        try:
            return max(1, int(os.getenv("TICM_MAX_LIVE_DAYS") or "31"))
        except ValueError:
            return 31

    @property
    def verify_ssl(self) -> bool:
        raw = os.getenv("NEW_TICM_VERIFY_SSL")
        if raw is None or not raw.strip():
            return True
        return raw.strip().lower() in ("1", "true", "yes", "on")

    def config_summary(self) -> dict[str, Any]:
        missing = []
        if not self.base_url:
            missing.append("NEW_TICM_BASE_URL")
        if not self.userid:
            missing.append("NEW_TICM_USERID")
        if not self.password:
            missing.append("NEW_TICM_PASSWORD")
        if not self.sign_key:
            missing.append("NEW_TICM_SIGN_KEY")
        if not self.org_ids:
            missing.append("NEW_TICM_ORG_IDS")
        if self.password_encoding != "base64":
            missing.append("NEW_TICM_PASSWORD_ENCODING(仅支持base64)")
        with self._lock:
            has_tok = bool(self.token)
        return {
            "configured": len(missing) == 0,
            "missing_fields": missing,
            "org_id_count": len(self.org_ids),
            "password_encoding": self.password_encoding,
            "verify_ssl": self.verify_ssl,
            "has_cached_token": has_tok,
        }

    def _http(self):
        if httpx is None:
            raise TICMAuthError("缺少 httpx 依赖，无法访问原厂 TICM 接口")
        sig = (self.timeout, self.verify_ssl)
        with self._lock:
            if self._client is not None and self._client_sig == sig:
                return self._client
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client = httpx.Client(timeout=sig[0], verify=sig[1], trust_env=False)
            self._client_sig = sig
            return self._client

    def _send(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        system_type: str = "",
        send_auth: bool = True,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise TICMAuthError("请先配置 NEW_TICM_BASE_URL")
        if not self.sign_key:
            raise TICMAuthError("请先配置 NEW_TICM_SIGN_KEY")
        trace_id = uuid.uuid4().hex
        query = urlencode(params or {})
        path_with_query = path + ("?" + query if query else "")
        method_u = method.upper()
        body = compact_dumps(payload).encode("utf-8") if payload is not None else b""
        timestamp = None
        if method_u == "GET" and "?" not in path_with_query:
            timestamp = str(now_ms())
            path_with_query += "?_t=" + timestamp
        if method_u != "GET" and not body:
            timestamp = str(now_ms())
        signing_body = compact_dumps({"_t": timestamp}).encode("utf-8") if (method_u != "GET" and not body) else body
        with self._lock:
            tok = self.token if send_auth else ""
        signature = compute_ticm_sign(self.sign_key, method_u, path_with_query, signing_body, tok, timestamp)
        headers = {
            "Accept": "application/json",
            "X-Trace-Id": trace_id,
            "Sign": signature,
        }
        if system_type:
            headers["X-System-Type"] = system_type
        if tok and send_auth:
            headers["Authorization"] = tok
        if method_u != "GET" and timestamp is not None:
            headers["_t"] = timestamp
        if payload is not None:
            headers["Content-Type"] = "application/json;charset=UTF-8"
        url = self.base_url + path_with_query
        try:
            resp = self._http().request(method_u, url, content=body if payload is not None else None, headers=headers)
            resp.raise_for_status()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            raise TICMError(
                "HTTP 请求失败" + (f"，状态码={status}" if status else ""),
                error_code="HTTP_ERROR",
            ) from None
        try:
            data = resp.json()
        except ValueError:
            raise TICMError("原厂响应不是有效 JSON", error_code="INVALID_RESPONSE") from None
        if not isinstance(data, dict) or data.get("code") != "000":
            msg = data.get("message", "未知业务失败") if isinstance(data, dict) else "响应格式错误"
            raise TICMError(f"API 业务失败: {sanitize_message(msg, 150)}", error_code="BUSINESS_ERROR")
        return data

    def login(self) -> bool:
        with self._lock:
            if not self.userid or not self.password:
                raise TICMAuthError("缺少原厂 TICM 账号或密码（NEW_TICM_USERID / NEW_TICM_PASSWORD）")
            if self.password_encoding != "base64":
                raise TICMAuthError("当前仅支持 NEW_TICM_PASSWORD_ENCODING=base64，启用 SM4 前拒绝登录")
            encoded_pwd = base64.b64encode(self.password.encode("utf-8")).decode("ascii")
            payload = {
                "userid": self.userid,
                "password": encoded_pwd,
                "deviceId": now_ms(),
                "code": "",
            }
            try:
                result = self._send("POST", "/ticm/cloudSystem/system/user/login", payload=payload, send_auth=False)
            except TICMError as exc:
                if "验证码" in str(exc):
                    raise TICMAuthError("原厂登录要求图形/短信验证码，MCP 不支持自动绕过") from None
                raise
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, dict) or not data.get("token"):
                raise TICMError("登录响应缺少 token", error_code="INVALID_RESPONSE")
            self.token = str(data["token"])
            return True

    def _send_with_reauth(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            if not self.token:
                self.login()
            try:
                return self._send(method, path, **kwargs)
            except TICMError as exc:
                if not any(k in str(exc) for k in ("登录状态已过期", "重新登录", "未登录")):
                    raise
                LOG.warning("TICM 登录态过期，自动重新登录重试")
                self.login()
                return self._send(method, path, **kwargs)

    def fetch_module(
        self,
        module: str,
        *,
        start_date: str,
        end_date: str,
        bond_code: str = "",
        max_pages: int = 50,
        max_rows: int | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if module not in MODULES:
            raise TICMError(f"不支持的模块: {module}", error_code="INVALID_REQUEST")
        s_dt = validate_date(start_date, "start_date")
        e_dt = validate_date(end_date, "end_date")
        if s_dt > e_dt:
            raise TICMError("start_date 不能晚于 end_date", error_code="INVALID_REQUEST")
        spec = MODULES[module]
        if spec["kind"] == "range":
            span = (date.fromisoformat(e_dt) - date.fromisoformat(s_dt)).days + 1
            if span > self.max_live_days:
                raise TICMError(
                    f"实时区间查询跨度 {span} 天超过上限 {self.max_live_days} 天，请缩小日期范围或改查本地 MySQL 固化口径",
                    error_code="RANGE_LIMIT_EXCEEDED",
                )

        all_rows: list[dict[str, Any]] = []
        page_no = 1
        expected: int | None = None
        seen_pages: set[str] = set()
        seen_accrual_ids: set[str] = set()
        size = int(spec["page_size"])
        fallback = spec.get("fallback_page_size")
        truncated_by_max_pages = False

        while page_no <= max_pages:
            payload = build_payload(
                module,
                org_ids=self.org_ids,
                start_date=s_dt,
                end_date=e_dt,
                page_no=page_no,
                page_size=size,
                bond_code=bond_code.strip(),
            )
            try:
                resp = self._send_with_reauth("POST", spec["path"], payload=payload, system_type=spec["system_type"])
                rows, total, page_info = page_records(resp, module=module, page_no=page_no)
            except TICMError:
                if page_no == 1 and fallback and size != fallback:
                    size = int(fallback)
                    continue
                raise

            if page_info.get("emptyDataAdopted"):
                return [], {
                    "module": module,
                    "module_label": MODULE_LABELS.get(module, module),
                    "total": 0,
                    "pages_fetched": 1,
                    "empty_data_adopted": True,
                    "truncated": False,
                }
            if expected is None:
                expected = total
            elif total != expected:
                raise TICMError("分页查询期间总数变化，拒绝返回不一致结果", error_code="PAGINATION_INCONSISTENT")
            if total == 0:
                return [], {
                    "module": module,
                    "module_label": MODULE_LABELS.get(module, module),
                    "total": 0,
                    "pages_fetched": page_no,
                    "empty_data_adopted": False,
                    "truncated": False,
                }
            if not rows:
                raise TICMError("分页中途返回空页", error_code="PAGINATION_INCONSISTENT")
            page_hash = hashlib.sha256(compact_dumps(rows).encode("utf-8")).hexdigest()
            if page_hash in seen_pages:
                raise TICMError("不同页返回完全相同数据，疑似服务端忽略分页参数", error_code="PAGINATION_INCONSISTENT")
            seen_pages.add(page_hash)

            if module == "accrual":
                for row in rows:
                    sid = str(row.get("ID") or "").strip()
                    if not sid or sid in seen_accrual_ids:
                        raise TICMError("计提摊销分页出现缺失或重复 ID，拒绝返回", error_code="PAGINATION_INCONSISTENT")
                    seen_accrual_ids.add(sid)

            all_rows.extend(rows)
            if max_rows is not None and len(all_rows) >= max_rows:
                all_rows = all_rows[:max_rows]
                break
            if len(all_rows) >= total:
                break
            page_no += 1
        else:
            truncated_by_max_pages = True

        total_count = expected or len(all_rows)
        return all_rows, {
            "module": module,
            "module_label": MODULE_LABELS.get(module, module),
            "total": total_count,
            "fetched_rows": len(all_rows),
            "pages_fetched": min(page_no, max_pages),
            "empty_data_adopted": False,
            "truncated": truncated_by_max_pages or len(all_rows) < total_count,
        }
