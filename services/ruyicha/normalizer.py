# -*- coding: utf-8 -*-
"""
如E查入参校验、标识类型推断与异构字段标准化模块。
"""

from __future__ import annotations

import re
from typing import Any

_CREDIT_CODE_RE = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}$", re.IGNORECASE)
_FORBIDDEN_SQL_CHARS_RE = re.compile(r"['\";\\%_]|--|/\*|\*/")


def validate_and_clean_keyword(raw: str, *, field_name: str = "enterprise_key") -> str:
    """严格清洗进入 nsec/rgapi 的企业查询关键词，防 SQL 拼接注入。"""
    cleaned = " ".join((raw or "").strip().split())
    if len(cleaned) < 2 or len(cleaned) > 100:
        raise ValueError(f"参数 {field_name} 长度必须在 2~100 个字符之间。")
    if _FORBIDDEN_SQL_CHARS_RE.search(cleaned):
        raise ValueError(f"参数 {field_name} 包含非法字符（禁止引号、分号、通配符或 SQL 注释符）。")
    return cleaned


def infer_key_type(enterprise_key: str) -> tuple[str, str, str]:
    """
    自动推断企业标识类型，返回 (keyType_002xxx, keywordType_002032, semantic_type)：
    - 18 位统一社会信用代码 -> ("33", "20", "credit_code")
    - 15 位纯数字注册号 -> ("34", "30", "reg_no")
    - 企业名称 -> ("32", "10", "ent_name")
    """
    k = enterprise_key.strip()
    if len(k) == 18 and (_CREDIT_CODE_RE.fullmatch(k) or k.upper().startswith("9")):
        return "33", "20", "credit_code"
    if len(k) == 15 and k.isdigit():
        return "34", "30", "reg_no"
    return "32", "10", "ent_name"


def to_fullwidth_parens(text: str) -> str:
    """联合征信接口 (002032/002034) 需要全角括号。"""
    return (text or "").replace("(", "（").replace(")", "）")


def clean_empty(value: Any) -> Any:
    """将 '-' 与纯空白字符串统一清洗为 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped == "-":
            return None
        return stripped
    return value


def parse_amount_wan(raw_value: Any, *, source_unit: str = "wan", currency: Any = None) -> dict[str, Any] | None:
    """
    金额标准化，统一输出万元口径：
    - 002001/002003/002007 等接口默认单位为万元 (source_unit='wan')；
    - 002032 的 regCapi 实测单位为元 (source_unit='yuan')，自动换算为万元。
    """
    val = clean_empty(raw_value)
    if val is None:
        return None
    cur = clean_empty(currency) or "人民币"
    try:
        num = float(str(val).replace(",", ""))
        if source_unit == "yuan":
            num = round(num / 10000.0, 4)
        else:
            num = round(num, 4)
        return {"amount": num, "unit": "万元", "currency": cur}
    except (TypeError, ValueError):
        return {"amount": str(val), "unit": "万元" if source_unit == "wan" else "元", "currency": cur}


def is_revoked_status(ent_status: Any) -> bool:
    """修正原前端 indexOf('销') > 0 漏掉首字为'销'的 Bug。"""
    text = str(ent_status or "")
    return ("销" in text) or ("吊" in text)


def truncate_text(value: Any, max_chars: int = 300) -> str | None:
    text = clean_empty(value)
    if not isinstance(text, str):
        return None
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "..."


def normalize_effective_flag(raw_flag: Any) -> str | None:
    val = clean_empty(raw_flag)
    if val is None:
        return None
    s = str(val).strip()
    if s == "1":
        return "有效(未移出/未结案)"
    if s == "0":
        return "已失效"
    return s
