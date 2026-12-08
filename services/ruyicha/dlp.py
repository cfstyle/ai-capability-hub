# -*- coding: utf-8 -*-
"""
如E查出口合规脱敏与 DLP 兜底扫描模块。
规则：
1. 手机号、座机、邮箱、18 位身份证号、内网 IP 与内部技术标识始终强制脱敏/剔除；
2. 工商公开自然人姓名（法人/股东/高管）默认不脱敏（mask_person_name=False），可通过后台 env_schema 开启。
"""

from __future__ import annotations

import re
from typing import Any

_INTERNAL_DROP_KEYS = {
    "channelseq",
    "brno",
    "tellerno",
    "crtno",
    "org_code",
    "app_id",
    "terminalno",
    "itemno",
    "subitemno",
    "agentserialno",
    "templatecode",
    "areacode",
    "channelcode",
    "ext_attributes",
    "guardiantoken",
}

_PERSON_NAME_KEYS = {
    "frname",
    "fr_name",
    "pername",
    "oper_man_name",
    "opermanname",
    "shaname",
    "person_name",
}

_CORP_NAME_HINTS = (
    "公司", "银行", "支行", "分行", "有限", "股份", "集团", "厂", "店",
    "合作社", "中心", "事务所", "研究院", "医院", "学校", "政府", "局",
    "委员会", "投资", "合伙", "实业", "担保", "园区", "股东", "自然人",
)

_ID_CARD_RE = re.compile(
    r"(?<!\d)([1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"
)
_MOBILE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_LANDLINE_RE = re.compile(r"(?<!\d)(0\d{2,3}-?\d{3,4})(\d{4})(?!\d)")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_PRIVATE_IP_RE = re.compile(
    r"(?<![\d.])(?:(?:10|32)\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])"
)
_CONN_LEAK_RE = re.compile(r"(?:jdbc:hive2://|redis://|guardianToken=)[^\s\"',}]+", re.IGNORECASE)


def mask_person_name_value(name: str) -> str:
    s = (name or "").strip()
    if not s or len(s) > 4 or any(h in s for h in _CORP_NAME_HINTS):
        return s
    if len(s) == 1:
        return "*"
    return s[0] + "*" * (len(s) - 1)


def mask_phone_or_tel(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s or s == "-":
        return None
    s = _MOBILE_RE.sub(lambda m: f"{m.group(1)[:3]}****{m.group(1)[-4:]}", s)
    s = _LANDLINE_RE.sub(r"\1****", s)
    if s.isdigit() and len(s) >= 7:
        return s[:-4] + "****"
    return s


def mask_email(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s or s == "-":
        return None
    return _EMAIL_RE.sub(r"\1***\2", s)


def dlp_scrub_string(text: str) -> str:
    s = _ID_CARD_RE.sub(lambda m: f"{m.group(1)[:6]}********{m.group(1)[-4:]}", text)
    s = _MOBILE_RE.sub(lambda m: f"{m.group(1)[:3]}****{m.group(1)[-4:]}", s)
    s = _EMAIL_RE.sub(r"\1***\2", s)
    s = _PRIVATE_IP_RE.sub("<INTERNAL_IP>", s)
    s = _CONN_LEAK_RE.sub("<REDACTED_CONN>", s)
    return s


_PERSON_COLLECTION_KEYS = frozenset({"shareholders", "managers", "beneficial_owners"})


def sanitize_output(
    obj: Any,
    *,
    mask_person_name: bool = False,
    _in_person_collection: bool = False,
) -> Any:
    """递归出口 DLP 清洗：剔除内部字段、脱敏 PII/内网 IP，可选脱敏自然人姓名。"""
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return dlp_scrub_string(obj)
    if isinstance(obj, list):
        return [
            sanitize_output(
                item,
                mask_person_name=mask_person_name,
                _in_person_collection=_in_person_collection,
            )
            for item in obj
        ]
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _INTERNAL_DROP_KEYS:
                continue
            if kl in {"tel", "telephone", "phone", "mobile"}:
                cleaned[k] = mask_phone_or_tel(v)
            elif kl in {"email", "e_mail"}:
                cleaned[k] = mask_email(v)
            elif mask_person_name and isinstance(v, str) and (
                kl in _PERSON_NAME_KEYS or (_in_person_collection and kl == "name")
            ):
                cleaned[k] = mask_person_name_value(v)
            else:
                cleaned[k] = sanitize_output(
                    v,
                    mask_person_name=mask_person_name,
                    _in_person_collection=(_in_person_collection or kl in _PERSON_COLLECTION_KEYS),
                )
        return cleaned
    return dlp_scrub_string(str(obj))
